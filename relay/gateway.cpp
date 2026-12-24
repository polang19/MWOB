#include "registry.hpp"
#include "rooms.hpp"
#include <sys/resource.h>
#include "rpc.hpp"
#include <asio.hpp>
#include <iostream>
#include <map>
#include <set>
#include <sstream>

using asio::ip::tcp;
using namespace std::chrono_literals;
using Error = asio::error_code;

struct Cluster {
    std::atomic<size_t> live{0};
    asio::io_context io;
    asio::thread_pool scheduler{2};
    std::map<std::string, tcp::endpoint> nodes;
    std::map<std::string, bool> rooms;
    size_t capacity;
    size_t pending = 0;
    Cluster() {
        if (!std::getenv("MWOB_REDIS_PORT") || !std::getenv("MWOB_NODES")) throw std::runtime_error("missing cluster configuration");
        std::istringstream list(std::getenv("MWOB_NODES"));
        std::string item;
        while (getline(list,item,',')) {
            auto pos = item.find('=');
            if (!pos || pos == std::string::npos) throw std::runtime_error("expected name=port");
            int port = std::stoi(item.substr(pos+1));
            if (port < 1 || port > 65535 || !nodes.emplace(item.substr(0,pos),
                    tcp::endpoint(asio::ip::address_v4::loopback(),port)).second)
                throw std::runtime_error("invalid node");
        }
        load_rooms(rooms);
        rlimit limits{};
        if (getrlimit(RLIMIT_NOFILE, &limits) || limits.rlim_cur < 32)
            throw std::runtime_error("insufficient file descriptors");
        capacity = std::min<size_t>((limits.rlim_cur - 24)/2, rooms.size()*2 + 256);
        if (const auto* cap = std::getenv("MWOB_MAX_TUNNELS"))
            capacity = std::min<size_t>(capacity, std::stoull(cap));
        if (!capacity) throw std::runtime_error("invalid tunnel limit");
        if (nodes.empty() || nodes.size()>128 || rooms.empty())
            throw std::runtime_error("empty or oversized cluster");
    }
};

class Tunnel : public std::enable_shared_from_this<Tunnel> {
    Cluster& cluster;
    tcp::socket sockets[2];
    asio::steady_timer timer;
    control::Decoder decoder;
    control::Call call;
    size_t received = 0;
    char blocks[2][16384];
    bool closed = false, eof[2]{};
    std::chrono::steady_clock::time_point last;
    bool connected = false;

    void stop() {
        if (closed) return;
        closed = true;
        Error ignored;
        timer.cancel();
        for (auto& s : sockets) s.close(ignored);
    }

    void watchdog() {
        timer.expires_at(last + (connected ? 75s : 5s));
        timer.async_wait([self=shared_from_this()](Error ec) {
            if (ec || self->closed) return;
            if (std::chrono::steady_clock::now() - self->last >= (self->connected ? 75s : 5s))
                self->stop();
            else self->watchdog();
        });
    }

    void pump(int i) {
        auto self = shared_from_this();
        sockets[i].async_read_some(asio::buffer(blocks[i]), [self,i](Error ec, size_t n) {
            if (self->closed) return;
            if (ec == asio::error::eof) {
                self->eof[i] = true;
                self->sockets[1-i].shutdown(tcp::socket::shutdown_send,ec);
                if (self->eof[1-i] || ec) self->stop();
                return;
            }
            if (ec) return self->stop();
            self->last = std::chrono::steady_clock::now();
            asio::async_write(self->sockets[1-i], asio::buffer(self->blocks[i], n),
                [self,i](Error err, size_t) {
                    if (err || self->closed) self->stop();
                    else self->pump(i);
                });
        });
    }

    void connect(const std::string& node) {
        if (closed) return;
        auto it = cluster.nodes.find(node);
        if (it == cluster.nodes.end()) return stop();
        sockets[1].async_connect(it->second,[self=shared_from_this()](Error ec) {
            if (ec || self->closed) return self->stop();
            self->sockets[1].set_option(tcp::no_delay(true),ec);
            asio::async_write(self->sockets[1],asio::buffer(self->decoder.frame,self->received),
                [self](Error err,size_t) {
                    if (err || self->closed) return self->stop();
                    self->connected = true;
                    self->last = std::chrono::steady_clock::now();
                    self->pump(0);
                    self->pump(1);
                });
        });
    }

    void header() {
        auto data = asio::buffer(decoder.frame+decoder.used, decoder.target-decoder.used);
        asio::async_read(sockets[0],data,[self=shared_from_this()](Error ec,size_t n) {
            if (ec || self->closed) return self->stop();
            self->received += n;
            auto state = self->decoder.advance(n,self->call);
            if (state == control::Decoder::More) return self->header();
            if (state != control::Decoder::Ready || !self->cluster.rooms.count(self->call.room))
                return self->stop();
            if (self->cluster.pending >= 512) return self->stop();
            ++self->cluster.pending;
            const auto deadline = self->last + 5s;
            asio::post(self->cluster.scheduler,[self,deadline] {
                thread_local Redis redis;
                std::string node;
                try {
                    std::vector<std::string> args{room_id(self->call.room),
                        self->call.method == control::Request::kJoin ? "join" : "query"};
                    for (auto& item : self->cluster.nodes) args.push_back(item.first);
                    if (std::chrono::steady_clock::now() + 400ms < deadline)
                        node = redis.eval(allocate_room,args);
                } catch (...) {}
                asio::post(self->cluster.io,[self,node] {
                    --self->cluster.pending;
                    self->connect(node);
                });
            });
        });
    }
public:
    Tunnel(Cluster& c,tcp::socket incoming)
        : cluster(c), sockets{std::move(incoming),tcp::socket(c.io)}, timer(c.io) { ++cluster.live; }
    ~Tunnel() { --cluster.live; }
    void run() {
        Error ignored;
        sockets[0].set_option(tcp::no_delay(true),ignored);
        last = std::chrono::steady_clock::now();
        watchdog();
        header();
    }
};

int main(int argc,char** argv) try {
    Cluster cluster;
    int port = argc > 1 ? std::stoi(argv[1]) : 45870;
    if (port < 0 || port > 65535) throw std::runtime_error("invalid port");
    tcp::acceptor server(cluster.io,{asio::ip::address_v4::loopback(),static_cast<unsigned short>(port)});
    std::cout << "gateway 127.0.0.1:" << server.local_endpoint().port() << std::endl;
    asio::signal_set signals(cluster.io,SIGINT,SIGTERM);
    signals.async_wait([&](Error,int) { cluster.io.stop(); });
    asio::steady_timer retry(cluster.io);
    bool fatal = false;
    std::function<void()> accept;
    accept = [&] {
        server.async_accept([&](Error ec,tcp::socket incoming) {
            if (!ec && cluster.live < cluster.capacity)
                std::make_shared<Tunnel>(cluster,std::move(incoming))->run();
            if (!ec || ec == asio::error::connection_aborted) accept();
            else if (ec.value() == EMFILE || ec.value() == ENFILE ||
                     ec.value() == ENOBUFS || ec.value() == ENOMEM) {
                retry.expires_after(100ms);
                retry.async_wait([&](Error err) { if (!err) accept(); });
            } else {
                std::cerr << "accept failed: " << ec.message() << '\n';
                fatal = true;
                cluster.io.stop();
            }
        });
    };
    accept();
    cluster.io.run();
    cluster.scheduler.stop();
    cluster.scheduler.join();
    return fatal ? 1 : 0;
} catch (const std::exception& e) {
    std::cerr << e.what() << '\n';
    return 1;
}
