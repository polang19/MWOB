#pragma once
#include <hiredis/hiredis.h>
#include <openssl/sha.h>
#include <atomic>
#include <chrono>
#include <cstdlib>
#include <cstdio>
#include <memory>
#include <random>
#include <stdexcept>
#include <string>
#include <sstream>
#include <thread>
#include <vector>

inline std::string room_id(const std::string& room) {
    unsigned char hash[SHA256_DIGEST_LENGTH];
    SHA256(reinterpret_cast<const unsigned char*>(room.data()), room.size(), hash);
    std::string result;
    for (auto c : hash) {
        result += "0123456789abcdef"[c >> 4];
        result += "0123456789abcdef"[c & 15];
    }
    return result;
}

// One connection per scheduler thread. Redis is never called from an I/O loop.
class Redis {
    std::unique_ptr<redisContext, decltype(&redisFree)> ctx{nullptr, redisFree};
public:
    std::string eval(const char* script, const std::vector<std::string>& args) {
        timeval timeout{0, 400000};
        if (!ctx || ctx->err) {
            const char* port = std::getenv("MWOB_REDIS_PORT");
            if (!port) return {};
            ctx.reset(redisConnectWithTimeout("127.0.0.1", std::stoi(port), timeout));
            if (!ctx || ctx->err || redisSetTimeout(ctx.get(), timeout) != REDIS_OK) {
                ctx.reset();
                return {};
            }
            if (auto password = std::getenv("MWOB_REDIS_PASSWORD")) {
                auto* r = static_cast<redisReply*>(redisCommand(ctx.get(), "AUTH %s", password));
                bool ok = r && r->type == REDIS_REPLY_STATUS;
                freeReplyObject(r);
                if (!ok) { ctx.reset(); return {}; }
            }
        }
        std::vector<const char*> argv{"EVAL", script, "0"};
        for (auto& arg : args) argv.push_back(arg.c_str());
        std::unique_ptr<redisReply, decltype(&freeReplyObject)> r(
            static_cast<redisReply*>(redisCommandArgv(ctx.get(), argv.size(), argv.data(), nullptr)),
            freeReplyObject);
        if (!r || r->type != REDIS_REPLY_STRING) return {};
        return std::string(r->str, r->len);
    }
};

// Node leases are fenced by process incarnation. Old shutdowns cannot remove
// the next owner's registration. A batch renews all live rooms in one command.
class Registry {
    std::atomic_bool done{false};
    std::thread thread;
    static constexpr auto heartbeat = R"lua(
local node, token = ARGV[1], ARGV[2]
local key = 'mwob:node:'..node
local current = redis.call('GET', key)
if current and current ~= token then return 'duplicate' end
redis.call('SET', key, token, 'EX', 5)
local now = tonumber(redis.call('TIME')[1])
local load = 'mwob:load:'..token
local conflicts = {}
for i=3,#ARGV do
  local room = 'mwob:route:'..ARGV[i]
  local owner = redis.call('GET',room)
  if not owner or owner == token then
    redis.call('SET',room,token,'EX',75)
    redis.call('ZADD',load,now+75,ARGV[i])
    redis.call('EXPIRE',load,80)
  else
    table.insert(conflicts, i-3)
  end
end
return 'ok '..table.concat(conflicts,' ')
)lua";
public:
    template<class Rooms> explicit Registry(Rooms& rooms) {
        if (!std::getenv("MWOB_REDIS_PORT")) return;
        if (!std::getenv("MWOB_NODE")) throw std::runtime_error("set MWOB_NODE");
        std::string node = std::getenv("MWOB_NODE");
        std::string token = node + ":" + std::to_string(std::random_device{}()) +
                            "-" + std::to_string(std::random_device{}());
        using State = typename Rooms::mapped_type;
        std::vector<std::pair<std::string, State*>> entries;
        for (auto& item : rooms) entries.emplace_back(room_id(item.first), &item.second);
        thread = std::thread([this,node,token,entries=std::move(entries)] {
            Redis redis;
            std::string previous = "starting";
            do {
                try {
                    std::vector<std::string> args{node,token};
                    std::vector<std::pair<State*,uint64_t>> snapshot;
                    for (auto& entry : entries) {
                        auto& room = *entry.second;
                        auto generation = room.generation.load();
                        if (!room.active.load() || generation == room.revoked.load()) continue;
                        args.push_back(entry.first);
                        snapshot.emplace_back(&room,generation);
                    }
                    auto result = redis.eval(heartbeat, args);
                    // An unavailable registry alone does not revoke live sessions.
                    // Fence only confirmed conflicts, scoped to the sampled generation.
                    if (result == "duplicate") {
                        for (auto [room,generation] : snapshot) room->revoked = generation;
                    } else if (result.rfind("ok ", 0) == 0) {
                        std::istringstream conflicts(result.substr(3));
                        size_t i;
                        while (conflicts >> i && i < snapshot.size())
                            snapshot[i].first->revoked = snapshot[i].second;
                        result = "ok";
                    }
                    if (result != previous)
                        std::fprintf(stderr, "registry %s\n", result.empty() ? "unavailable" : result.c_str());
                    previous = result;
                } catch (...) { previous.clear(); }
                for (int i=0; i<10 && !done; ++i)
                    std::this_thread::sleep_for(std::chrono::milliseconds(100));
            } while (!done);
            try {
                redis.eval("if redis.call('get',ARGV[1]) == ARGV[2] then redis.call('del',ARGV[1]) end return 'ok'",
                           {"mwob:node:"+node,token});
            } catch (...) {}
        });
    }
    ~Registry() {
        done = true;
        if (thread.joinable()) thread.join();
    }
};

inline constexpr auto allocate_room = R"lua(
local route = 'mwob:route:'..ARGV[1]
local owner = redis.call('GET',route)
local now = tonumber(redis.call('TIME')[1])
local best, count, chosen
for i=3,#ARGV do
  local token = redis.call('GET','mwob:node:'..ARGV[i])
  if token then
    if owner == token then best,chosen=token,ARGV[i] break end
    local load = 'mwob:load:'..token
    redis.call('ZREMRANGEBYSCORE',load,'-inf',now)
    local n = redis.call('ZCARD',load)
    if not count or n<count then best,count,chosen=token,n,ARGV[i] end
  end
end
if not best then return '' end
if ARGV[2]=='join' then
  redis.call('SET',route,best,'EX',75)
  redis.call('ZADD','mwob:load:'..best,now+75,ARGV[1])
  redis.call('EXPIRE','mwob:load:'..best,80)
end
return chosen
)lua";
