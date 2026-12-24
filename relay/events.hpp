#pragma once
#include <atomic>
#include <chrono>
#include <cstdint>
#include <string>
#include <thread>

struct Event {
    uint64_t id, bytes, duration_ms, unix_ms;
    enum Kind { opened, eof, failed, idle, stopped } kind;
};

class Events {
    int sockets[2]{-1, -1};
    std::atomic<uint64_t> next{1}, dropped{0}, delivered{0};
    std::thread thread;
    void publish(std::string brokers, std::string node);
public:
    void start();
    uint64_t open();
    void emit(uint64_t id, Event::Kind kind, uint64_t bytes, uint64_t elapsed) noexcept;
    ~Events();
};
inline Events events;
