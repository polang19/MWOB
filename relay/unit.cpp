#include "session.hpp"
#include <iostream>
#include <stdexcept>
#include <string>
#include <sys/socket.h>

namespace {
void check(bool ok, const char* msg) {
    if (!ok) throw std::runtime_error(msg);
}
void decoder() {
    const std::string room(32, 'a');
    control::Decoder d{};
    control::Call call;
    auto feed = [&](const std::string& wire, size_t chunk) {
        size_t off = 0;
        while (off < wire.size()) {
            size_t n = std::min(std::min(wire.size()-off, chunk), d.target-d.used);
            std::memcpy(d.frame+d.used, wire.data()+off, n);
            off += n;
            auto state = d.advance(n, call);
            if (state != control::Decoder::More) return state;
        }
        return control::Decoder::More;
    };
    for (size_t chunk = 1; chunk <= 40; ++chunk) {
        control::Request req;
        req.set_id(123456);
        req.set_room(room);
        req.mutable_join();
        std::string data = req.SerializeAsString();
        std::string frame = "MR04";
        frame += char(0);
        frame += static_cast<char>(data.size());
        check(feed(frame + data, chunk) == control::Decoder::Ready, "partial RPC");
        check(call.id == req.id() && call.room == room && call.method == control::Request::kJoin, "RPC join");
        call = {};
        check(feed("MS01"+room, chunk) == control::Decoder::Ready && call.method == control::Request::kStatus, "status");
        check(feed("MW01"+room, chunk) == control::Decoder::Ready && call.method == control::Request::kJoin, "legacy join");
    }
    check(feed(std::string("MR04\x02\x01",6), 1) == control::Decoder::Invalid, "oversize");
}
void replies() {
    control::Call c;
    auto r = c.encode(control::Response::INITIATOR);
    check(r.size == 1 && r.data[0] == '1', "legacy reply");
    c.id = UINT64_MAX;
    r = c.encode(control::Response::PONG);
    control::Response parsed;
    check(r.size > 6 && parsed.ParseFromArray(r.data+6, r.size-6), "decode");
    check(parsed.id() == c.id && parsed.result() == control::Response::PONG, "RPC correlation");
}
void buffers() {
    for (size_t n : {1, 63, 64, 65, 16384}) {
        Block b;
        std::string payload(n, 'x');
        check(b.queue(payload.data(), n) && b.end == n && !b.empty(), "queue");
        check(bool(b.spill) == (n > 64), "allocation");
        check(!std::memcmp(b.data(), payload.data(), n), "contents");
    }
}
void session() {
    int a[2], b[2];
    check(!socketpair(AF_UNIX,SOCK_STREAM|SOCK_NONBLOCK,0,a), "pair a");
    check(!socketpair(AF_UNIX,SOCK_STREAM|SOCK_NONBLOCK,0,b), "pair b");
    Room room;
    room.active = true;
    room.generation = 7;
    Pair p{{a[0], b[0]}, {}, &room};
    {
        Session s(p);
        check(!p.room && !s.revoked(), "transfer");
        check(write(a[1],"abc",3)==3 && s.pump(0,EPOLLIN), "pump");
        char buf[3];
        check(read(b[1],buf,3)==3 && !std::memcmp(buf,"abc",3), "forward");
        room.revoked = 7;
        check(!s.pump(1,EPOLLIN), "revocation");
    }
    check(!room.active, "release");
    close(a[1]);
    close(b[1]);
}
}
int main(int argc, char** argv) try {
    if (argc != 2) return 2;
    const std::string name = argv[1];
    if (name == "decoder") decoder();
    else if (name == "replies") replies();
    else if (name == "buffers") buffers();
    else if (name == "session") session();
    else return 2;
    return 0;
} catch (const std::exception& err) {
    std::cerr << err.what() << '\n';
    return 1;
}
