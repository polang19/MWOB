#pragma once
#include "session.hpp"
#include <cstdio>
#include <memory_resource>
#include <stdexcept>
#include <thread>
#include <unordered_map>

class Worker {
    int ep = epoll_create1(EPOLL_CLOEXEC);
    int queue[2]{-1, -1};
    std::atomic_bool failed{false};
    std::thread thread;

    void run() {
        std::pmr::pool_options opts{};
        opts.largest_required_pool_block = 65536;
        opts.max_blocks_per_chunk = 16;
        std::pmr::unsynchronized_pool_resource pool(opts);
        std::pmr::unordered_map<uint64_t, Session> sessions(&pool);
        uint64_t next = 2; // never use recycled file descriptors as event IDs
        auto sweep = Clock::now();
        epoll_event batch[128];
        for (;;) {
            int count = epoll_wait(ep, batch, 128, 500);
            if (count < 0 && errno != EINTR) throw std::runtime_error("epoll_wait failed");
            for (int j = 0; j < count; ++j) {
                uint64_t key = batch[j].data.u64;
                if (!key) {
                    Pair p{};
                    auto n = recv(queue[1], &p, sizeof p, MSG_DONTWAIT);
                    if (!n) return;
                    if (n < 0) continue;
                    decltype(sessions)::iterator it;
                    try {
                        it = sessions.try_emplace(next, p).first;
                    } catch (const std::bad_alloc&) {
                        if (p.room) {
                            for (int fd : p.fd) close(fd);
                            p.room->active = false;
                        }
                        std::fputs("session allocation failed\n", stderr);
                        continue;
                    }
                    if (!it->second.arm(ep, next)) {
                        it->second.reason = Event::failed;
                        sessions.erase(it);
                    }
                    next += 2;
                    continue;
                }
                auto id = key & ~uint64_t(1);
                auto it = sessions.find(id);
                if (it == sessions.end()) continue;
                if (!it->second.pump(key & 1, batch[j].events)
                    || !it->second.arm(ep, id)) {
                    auto& session = it->second;
                    session.reason = session.fin_sent[0] && session.fin_sent[1] ?
                        Event::eof : Event::failed;
                    sessions.erase(it);
                }
            }
            auto now = Clock::now();
            if (now >= sweep) {
                for (auto it = sessions.begin(); it != sessions.end();) {
                    if (it->second.revoked() || now - it->second.last > 30s) {
                        it->second.reason = it->second.revoked() ? Event::failed : Event::idle;
                        it = sessions.erase(it);
                    }
                    else ++it;
                }
                sweep = now + 1s;
            }
        }
    }

public:
    Worker() {
        try {
            if (ep < 0 || socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, queue))
                throw std::runtime_error("worker init failed");
            epoll_event ev{};
            ev.events = EPOLLIN;
            if (epoll_ctl(ep, EPOLL_CTL_ADD, queue[1], &ev))
                throw std::runtime_error("worker queue failed");
            thread = std::thread([this] {
                try {
                    run();
                } catch (...) {
                    failed = true;
                    std::fputs("relay worker failed\n", stderr);
                }
            });
        } catch (...) {
            for (int fd : queue) if (fd >= 0) close(fd);
            if (ep >= 0) close(ep);
            throw;
        }
    }
    bool healthy() const { return !failed.load(); }
    bool submit(Pair p) {
        return send(queue[0], &p, sizeof p, MSG_DONTWAIT | MSG_NOSIGNAL) == sizeof p;
    }
    ~Worker() {
        close(queue[0]);
        thread.join();
        // A failed worker may have unclaimed pairs in its handoff queue.
        Pair p{};
        while (recv(queue[1], &p, sizeof p, MSG_DONTWAIT) == sizeof p) {
            for (int fd : p.fd) close(fd);
            p.room->active = false;
        }
        close(queue[1]);
        close(ep);
    }
};
