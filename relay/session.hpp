#pragma once
#include "rpc.hpp"
#include "events.hpp"

#include <sys/epoll.h>
#include <sys/socket.h>
#include <unistd.h>
#include <atomic>
#include <chrono>
#include <cerrno>
#include <cstdint>
#include <initializer_list>
#include <memory>
#include <new>


using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;

struct Room {
    uint64_t waiting = 0; // owned by the registration loop
    std::atomic_bool active{false};
    std::atomic<uint64_t> generation{0}, revoked{0};
};

struct Pair {
    int fd[2];
    control::Reply greeting[2];
    Room* room; // stable until all workers have joined
};

// One bounded buffer per direction. Pause reads until the opposite socket
// has drained the previous block. Never queue unlimited mouse/clipboard data.
struct Block {
    char small[64]; // greetings and short writes
    std::unique_ptr<char[]> spill;
    char* data() { return spill ? spill.get() : small; }
    bool queue(const char* tail, size_t len) {
        if (len > sizeof small) {
            spill.reset(new (std::nothrow) char[len]);
            if (!spill) return false;
        }
        std::memcpy(data(), tail, len);
        begin = 0;
        end = len;
        return true;
    }
    size_t begin = 0, end = 0;
    bool empty() const { return begin == end; }
};

struct Session {
    Pair pair;
    Block out[2];
    uint32_t interests[2]{};
    bool greeting_sent[2]{};
    bool eof[2]{};
    bool fin_sent[2]{};
    Clock::time_point started = Clock::now(), last = started;
    uint64_t event_id = events.open(), bytes = 0;
    Event::Kind reason = Event::stopped;

    bool revoked() const {
        return pair.room->revoked.load() == pair.room->generation.load();
    }

    Session(const Session&) = delete;
    explicit Session(Pair& p) noexcept : pair(p) {
        p.room = nullptr; // ownership transferred, even if map rehash later fails
        for (int i : {0, 1}) {
            const auto& reply = pair.greeting[i];
            std::memcpy(out[i].small, reply.data, reply.size);
            out[i].end = reply.size;
        }
    }
    ~Session() {
        for (int fd : pair.fd) close(fd);
        pair.room->active = false;
        events.emit(event_id, reason, bytes,
                    std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now()-started).count());
    }

    bool arm(int ep, uint64_t id) {
        for (int i : {0, 1}) {
            epoll_event ev{};
            ev.data.u64 = id + i;
            // recv() == 0 is authoritative. FIN may arrive with unread data.
            if (!eof[i] && out[1-i].empty()) ev.events |= EPOLLIN;
            if (!out[i].empty()) ev.events |= EPOLLOUT;
            // HUP is level-triggered even with an empty interest mask.
            if (ev.events == interests[i]) continue;
            int op = !ev.events ? EPOLL_CTL_DEL :
                interests[i] ? EPOLL_CTL_MOD : EPOLL_CTL_ADD;
            if (epoll_ctl(ep, op, pair.fd[i], &ev)) return false;
            interests[i] = ev.events;
        }
        return true;
    }

    bool pump(int i, uint32_t events) {
        if (revoked() || (events & EPOLLERR)) return false;
        const int fd = pair.fd[i];
        Block& tx = out[i];
        Block& rx = out[1-i];
        if ((events & EPOLLOUT) && !tx.empty()) {
            auto n = send(fd, tx.data() + tx.begin, tx.end - tx.begin, MSG_NOSIGNAL);
            if (n > 0) {
                // Count forwarded payload only, excluding both role greetings.
                if (greeting_sent[i]) bytes += n;
                tx.begin += n;
                if (tx.empty()) { greeting_sent[i] = true; tx.spill.reset(); }
                last = Clock::now();
            } else if (!n || (errno != EAGAIN && errno != EINTR)) return false;
        }
        if ((events & (EPOLLIN | EPOLLHUP)) && !eof[i] && rx.empty()) {
            // Each reactor runs callbacks serially. A successful immediate
            // write needs neither a per-session buffer nor another epoll turn.
            static thread_local char scratch[16384];
            auto n = recv(fd, scratch, sizeof scratch, 0);
            if (n > 0) {
                auto sent = send(pair.fd[1-i], scratch, n, MSG_NOSIGNAL);
                if (sent < 0) {
                    if (errno != EAGAIN && errno != EINTR) return false;
                    sent = 0;
                }
                bytes += sent;
                if (sent < n && !rx.queue(scratch + sent, n - sent)) return false;
                last = Clock::now();
            } else if (!n) {
                eof[i] = true;
            } else if (errno != EAGAIN && errno != EINTR) return false;
        }
        // Forward each FIN only after its data, leaving the reverse path open.
        for (int dst : {0, 1}) {
            if (eof[1-dst] && out[dst].empty() && !fin_sent[dst]) {
                if (shutdown(pair.fd[dst], SHUT_WR) < 0 && errno != ENOTCONN)
                    return false;
                fin_sent[dst] = true;
            }
        }
        return !(fin_sent[0] && fin_sent[1]);
    }
};
