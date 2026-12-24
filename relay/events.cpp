#include "events.hpp"
#include <cstdio>
#include <cstdlib>
#include <stdexcept>
#include <unistd.h>
#include <sys/socket.h>
#include <poll.h>
#include <random>
#include <memory>
#ifdef MWOB_KAFKA
#include <librdkafka/rdkafka.h>
#endif

void Events::start() {
    auto brokers = std::getenv("MWOB_KAFKA");
    if (!brokers || !*brokers) return;
#ifndef MWOB_KAFKA
    throw std::runtime_error("build with MWOB_KAFKA enabled");
#else
    auto node = std::getenv("MWOB_NODE");
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, sockets))
        throw std::runtime_error("event queue init failed");
    thread = std::thread([this, brokers, node] {
        try { publish(brokers, node ? node : "local"); }
        catch (...) { std::fputs("event publisher stopped\n", stderr); }
    });
#endif
}

uint64_t Events::open() {
    if (sockets[0] < 0) return 0;
    auto id = next.fetch_add(1);
    emit(id, Event::opened, 0, 0);
    return id;
}

void Events::emit(uint64_t id, Event::Kind kind, uint64_t bytes, uint64_t elapsed) noexcept {
    if (!id) return;
    using namespace std::chrono;
    auto now = duration_cast<milliseconds>(system_clock::now().time_since_epoch());
    Event event{id, bytes, elapsed, uint64_t(now.count()), kind};
    if (send(sockets[0], &event, sizeof event, MSG_DONTWAIT | MSG_NOSIGNAL) != sizeof event)
        ++dropped;
}

Events::~Events() {
    if (sockets[0] < 0) return;
    close(sockets[0]);
    if (thread.joinable()) thread.join();
    close(sockets[1]);
    std::fprintf(stderr, "events delivered=%llu dropped=%llu\n",
                 (unsigned long long)delivered.load(), (unsigned long long)dropped.load());
}

#ifdef MWOB_KAFKA
void Events::publish(std::string brokers, std::string node) {
    using namespace std;
    auto conf = rd_kafka_conf_new();
    char error[512]{};
    auto set = [&](const char* key, const char* value) {
        if (rd_kafka_conf_set(conf, key, value, error, sizeof error) != RD_KAFKA_CONF_OK) {
            rd_kafka_conf_destroy(conf);
            throw runtime_error(error);
        }
    };
    set("bootstrap.servers", brokers.c_str());
    set("queue.buffering.max.messages", "4096");
    set("message.timeout.ms", "3000");
    set("enable.idempotence", "true");
    rd_kafka_conf_set_opaque(conf, this);
    rd_kafka_conf_set_dr_msg_cb(conf, [](rd_kafka_t*, const rd_kafka_message_t* m, void* opaque) {
        auto& owner = *static_cast<Events*>(opaque);
        if (m->err) ++owner.dropped;
        else ++owner.delivered;
    });
    auto* raw = rd_kafka_new(RD_KAFKA_PRODUCER, conf, error, sizeof error);
    if (!raw) {
        rd_kafka_conf_destroy(conf);
        throw runtime_error(error);
    }
    unique_ptr<rd_kafka_t, decltype(&rd_kafka_destroy)> producer(raw, rd_kafka_destroy);
    unique_ptr<rd_kafka_topic_t, decltype(&rd_kafka_topic_destroy)> topic(
        rd_kafka_topic_new(raw, "mwob.session.v1", nullptr), rd_kafka_topic_destroy);
    if (!topic) throw runtime_error("topic");
    auto prefix = node + "-" + to_string(random_device{}()) + "-" + to_string(random_device{}()) + "-";
    const char* reasons[] = {"opened", "eof", "io_error", "idle", "shutdown"};
    pollfd input{sockets[1], POLLIN, 0};
    for (;;) {
        rd_kafka_poll(raw, 0);
        if (poll(&input, 1, 100) <= 0) continue;
        Event e{};
        auto n = recv(sockets[1], &e, sizeof e, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n != sizeof e) break;
        auto id = prefix + to_string(e.id);
        auto payload = string(R"({"v":1,"node":")") + node + R"(","session":")" + id +
            R"(","event":")" + (e.kind == Event::opened ? "opened" : "closed") +
            R"(","reason":")" + reasons[e.kind] + R"(","bytes":)" + to_string(e.bytes) +
            R"(,"duration_ms":)" + to_string(e.duration_ms) + R"(,"ts_ms":)" + to_string(e.unix_ms) + "}";
        if (rd_kafka_produce(topic.get(), RD_KAFKA_PARTITION_UA, RD_KAFKA_MSG_F_COPY,
                             payload.data(), payload.size(), id.data(), id.size(), nullptr))
            ++dropped;
    }
    if (rd_kafka_flush(raw, 1200) != RD_KAFKA_RESP_ERR_NO_ERROR) {
        rd_kafka_purge(raw, RD_KAFKA_PURGE_F_QUEUE | RD_KAFKA_PURGE_F_INFLIGHT);
        rd_kafka_poll(raw, 0);
    }
}
#endif
