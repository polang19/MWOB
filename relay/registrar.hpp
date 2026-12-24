#pragma once

#include "session.hpp"
#include <algorithm>
#include <optional>
#include <set>
#include <string>
#include <string_view>
#include <system_error>
#include <unordered_map>
#include <utility>

using Rooms = std::unordered_map<std::string, Room>;

// Single-owner descriptor. Only a successful match transfers sockets to workers.
class Descriptor {
    int value;
public:
    explicit Descriptor(int fd) : value(fd) {
        if (fd < 0) throw std::system_error(errno, std::generic_category(), "descriptor");
    }
    Descriptor(Descriptor&& other) noexcept : value(other.release()) {}
    Descriptor(const Descriptor&) = delete;
    Descriptor& operator=(const Descriptor&) = delete;
    ~Descriptor() { if (value >= 0) close(value); }
    int get() const { return value; }
    int release() { return std::exchange(value, -1); }
};

class Registrar {
    struct Join {
        Descriptor socket;
        control::Decoder decoder;
        control::Call call;
        control::Reply output;
        size_t offset = 0;
        bool persistent = false;
        Room* room = nullptr;
        Clock::time_point deadline = Clock::now() + 5s;
        explicit Join(Descriptor&& fd) : socket(std::move(fd)) {}
        ~Join() { if (room) room->waiting = 0; }
    };

    Descriptor ep{epoll_create1(EPOLL_CLOEXEC)};
    Rooms& rooms;
    uint64_t sequence = 0; // zero belongs to the listener
    std::unordered_map<uint64_t, Join> clients;
    std::set<std::pair<Clock::time_point, uint64_t>> deadlines;

    bool watch(int op, int fd, uint64_t id, uint32_t events) {
        epoll_event ev{};
        ev.data.u64 = id;
        ev.events = events;
        return epoll_ctl(ep.get(), op, fd, &ev) == 0;
    }

    int remove(uint64_t id, bool transfer = false) {
        auto it = clients.find(id);
        auto& request = it->second;
        deadlines.erase({request.deadline, id});
        int fd = -1;
        if (transfer) {
            // A transferred descriptor stays open, so close() cannot implicitly
            // unregister it from the main loop.
            if (epoll_ctl(ep.get(), EPOLL_CTL_DEL, request.socket.get(), nullptr))
                throw std::system_error(errno, std::generic_category(), "detach");
            fd = request.socket.release();
        }
        clients.erase(it);
        return fd;
    }

    void validate_waiter(Room& room) {
        if (!room.waiting) return;
        auto& first = clients.at(room.waiting);
        char byte;
        ssize_t n;
        do {
            n = recv(first.socket.get(), &byte, 1, MSG_PEEK | MSG_DONTWAIT);
        } while (n < 0 && errno == EINTR);
        if (n >= 0 || errno != EAGAIN || Clock::now() >= first.deadline)
            remove(room.waiting);
    }

    void flush(uint64_t id, Join& req) {
        int fd = req.socket.get();
        auto& out = req.output;
        auto n = send(fd, out.data + req.offset, out.size - req.offset, MSG_NOSIGNAL);
        if (n > 0) req.offset += n;
        else if (!n || (errno != EINTR && errno != EAGAIN)) {
            remove(id);
            return;
        }
        if (req.offset < out.size) {
            if (!watch(EPOLL_CTL_MOD, fd, id, EPOLLOUT)) remove(id);
            return;
        }
        if (!req.persistent || !watch(EPOLL_CTL_MOD, fd, id, EPOLLIN)) {
            remove(id);
            return;
        }
        // A persistent channel can pipeline requests. Only one bounded
        // response is buffered at a time. No read-ahead into a Link stream.
        req.call = {};
        req.output = {};
        req.offset = 0;
        deadlines.erase({req.deadline, id});
        req.deadline = Clock::now() + 30s;
        deadlines.emplace(req.deadline, id);
    }

    void reply(uint64_t id, Join& req, control::Result code) {
        req.output = req.call.encode(code);
        flush(id, req);
    }

public:
    Registrar(Rooms& table, int listener) : rooms(table) {
        if (!watch(EPOLL_CTL_ADD, listener, 0, EPOLLIN))
            throw std::system_error(errno, std::generic_category(), "listener");
    }

    void add(int fd) {
        Descriptor incoming(fd);
        if (clients.size() >= rooms.size() + 256) return;
        auto id = ++sequence;
        auto& request = clients.try_emplace(id, std::move(incoming)).first->second;
        if (!watch(EPOLL_CTL_ADD, fd, id, EPOLLIN)) {
            clients.erase(id);
            return;
        }
        deadlines.emplace(request.deadline, id);
    }

    int wait(epoll_event* batch, int capacity) {
        auto now = Clock::now();
        while (!deadlines.empty() && deadlines.begin()->first <= now)
            remove(deadlines.begin()->second);
        // Bound idle wait for worker health checks and signal-driven shutdown.
        auto timeout = 250ms;
        if (!deadlines.empty())
            timeout = std::min(timeout, std::chrono::ceil<std::chrono::milliseconds>(
                deadlines.begin()->first - now));
        int n = epoll_wait(ep.get(), batch, capacity, int(timeout.count()));
        if (n < 0 && errno != EINTR)
            throw std::system_error(errno, std::generic_category(), "epoll_wait");
        return std::max(n, 0);
    }

    std::optional<Pair> process(uint64_t id, uint32_t events) {
        auto it = clients.find(id);
        if (it == clients.end()) return {}; // stale event in the current batch
        auto& req = it->second;
        if (req.room || Clock::now() >= req.deadline || (events & (EPOLLERR | EPOLLHUP))) {
            remove(id);
            return {};
        }
        if (req.output.size) {
            flush(id, req);
            return {};
        }
        auto& decoder = req.decoder;
        auto n = recv(req.socket.get(), decoder.frame + decoder.used,
                      decoder.target - decoder.used, 0);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) return {};
        if (n <= 0) {
            remove(id);
            return {};
        }
        auto state = decoder.advance(n, req.call);
        if (state == control::Decoder::More) return {};
        if (state == control::Decoder::Invalid || (req.persistent && !req.call.id)) {
            remove(id);
            return {};
        }
        using control::Request;
        using control::Response;
        auto found = rooms.find(req.call.room);
        if (found == rooms.end()) {
            reply(id, req, Response::DENIED);
            return {};
        }
        auto& room = found->second;
        validate_waiter(room);
        bool busy = room.active.load();
        switch (req.call.method) {
        case Request::kJoin:
            if (req.persistent || busy) {
                reply(id, req, req.persistent ? Response::UNKNOWN_METHOD : Response::BUSY);
                return {};
            }
            break;
        case Request::kStatus:
            req.persistent = req.call.id != 0;
            reply(id, req, busy ? Response::PAIRED :
                  room.waiting ? Response::WAITING : Response::IDLE);
            return {};
        case Request::kPing:
            req.persistent = true;
            reply(id, req, Response::PONG);
            return {};
        default:
            reply(id, req, Response::UNKNOWN_METHOD);
            return {};
        }
        if (!room.waiting) {
            room.waiting = id;
            req.room = &room;
            deadlines.erase({req.deadline, id});
            req.deadline = Clock::now() + 60s;
            deadlines.emplace(req.deadline, id);
            return {};
        }
        auto hello = clients.at(room.waiting).call.encode(Response::RESPONDER);
        auto welcome = req.call.encode(Response::INITIATOR);
        Descriptor first(remove(room.waiting, true));
        int second = remove(id, true);
        ++room.generation;
        room.active = true;
        return Pair{{first.release(), second}, {hello, welcome}, &room};
    }
};
