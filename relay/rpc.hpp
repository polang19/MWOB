#pragma once
#include "mwob_rpc.pb.h"
#include <cstdint>
#include <cstring>
#include <stdexcept>
#include <string>
#include <string_view>

namespace control {
using Request = mwob::rpc::Request;
using Response = mwob::rpc::Response;
using Result = Response::Result;
constexpr size_t limit = 512;

// A fixed-size, trivially copyable response can cross the worker socketpair.
struct Reply {
    char data[32]{};
    size_t size = 0;
};

struct Call {
    uint64_t id = 0; // legacy frames have no id
    std::string room;
    Request::MethodCase method = Request::METHOD_NOT_SET;

    Reply encode(Result result) const {
        Reply out;
        if (!id) {
            switch (result) {
            case Response::IDLE: out.data[0] = 'I'; break;
            case Response::WAITING: out.data[0] = 'W'; break;
            case Response::PAIRED: out.data[0] = 'A'; break;
            case Response::RESPONDER: out.data[0] = '0'; break;
            case Response::INITIATOR: out.data[0] = '1'; break;
            default: out.data[0] = 'X';
            }
            out.size = 1;
            return out;
        }
        Response response;
        response.set_id(id);
        response.set_result(result);
        auto n = response.ByteSizeLong();
        if (n > sizeof(out.data)-6 || !response.SerializeToArray(out.data+6, n))
            throw std::length_error("RPC response overflow");
        std::memcpy(out.data, "MR04", 4);
        out.data[4] = 0;
        out.data[5] = static_cast<char>(n);
        out.size = n + 6;
        return out;
    }
};

struct Decoder {
    char frame[limit + 6];
    size_t used = 0, target = 4;
    enum State { More, Ready, Invalid };

    State advance(size_t n, Call& call) {
        used += n;
        if (used < target) return More;
        std::string_view tag(frame, 4);
        if (target == 4) {
            if (tag == "MR04") target = 6;
            else if (tag == "MS01" || tag == "MW01") target = 36;
            else return Invalid;
            return More;
        }
        if (tag != "MR04") {
            call.room.assign(frame + 4, 32);
            call.method = tag == "MS01" ? Request::kStatus : Request::kJoin;
        } else if (target == 6) {
            auto* bytes = reinterpret_cast<const unsigned char*>(frame);
            size_t length = bytes[4] * 256 + bytes[5];
            if (!length || length > limit) return Invalid;
            target += length;
            return More;
        } else {
            Request req;
            if (!req.ParseFromArray(frame + 6, target - 6) || !req.id()) return Invalid;
            call.id = req.id();
            call.room = req.room();
            call.method = req.method_case();
        }
        used = 0;
        target = 4;
        return Ready;
    }
};
} // namespace control
