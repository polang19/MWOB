#include "worker.hpp"
#include "rooms.hpp"
#ifdef MWOB_CLUSTER
#include "registry.hpp"
#endif
#include <arpa/inet.h>
#include <netinet/tcp.h>
#include "registrar.hpp"
#include <csignal>
#include <iostream>
#include <memory>
#include <sstream>
#include <vector>
#include <string_view>
#include <cstdlib>

namespace {
volatile std::sig_atomic_t stopping = 0;
void stop(int) { stopping = 1; }

int listen_local(int port) {
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    Descriptor owner(fd);
    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof yes);
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons(port);
    if (fd < 0 || bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof addr) || listen(fd, 256))
        throw std::runtime_error("cannot listen on loopback");
    socklen_t len = sizeof addr;
    getsockname(fd, reinterpret_cast<sockaddr*>(&addr), &len);
    std::cout << "listening 127.0.0.1:" << ntohs(addr.sin_port) << std::endl;
    return owner.release();
}

void serve(int port, int threads) {
    Rooms rooms;
    load_rooms(rooms);
    if (auto node = std::getenv("MWOB_NODE")) {
        const std::string name(node);
        if (name.empty() || name.size() > 48 ||
            name.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_") != std::string::npos)
            throw std::runtime_error("invalid MWOB_NODE");
    }
    events.start();
    std::vector<std::unique_ptr<Worker>> workers;
    for (int i = 0; i < threads; ++i) workers.push_back(std::make_unique<Worker>());
    size_t next = 0;
    Descriptor listener(listen_local(port));
    Registrar registrar(rooms, listener.get());
#ifdef MWOB_CLUSTER
    Registry registry(rooms);
#else
    if (std::getenv("MWOB_REDIS_PORT")) throw std::runtime_error("build with MWOB_CLUSTER enabled");
#endif
    epoll_event batch[128];
    while (!stopping) {
        for (auto& worker : workers) {
            if (!worker->healthy()) worker = std::make_unique<Worker>();
        }
        int count = registrar.wait(batch, 128);
        bool accepting = false;
        for (int i = 0; i < count; ++i) {
            if (!batch[i].data.u64) {
                accepting = true;
                continue;
            }
            auto pair = registrar.process(batch[i].data.u64, batch[i].events);
            if (!pair) continue;
            // A full worker queue should not prevent other workers accepting.
            bool sent = false;
            for (size_t k = 0; k < workers.size() && !sent; ++k)
                sent = workers[next++ % workers.size()]->submit(*pair);
            if (!sent) {
                for (int fd : pair->fd) close(fd);
                pair->room->active = false;
            }
        }
        if (!accepting) continue;
        for (int i = 0; i < 64; ++i) {
            int fd = accept4(listener.get(), nullptr, nullptr, SOCK_NONBLOCK | SOCK_CLOEXEC);
            if (fd < 0) {
                if (errno == EMFILE || errno == ENFILE) std::this_thread::sleep_for(50ms);
                break;
            }
            int yes = 1;
            setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof yes);
            registrar.add(fd);
        }
    }
}
}

int main(int argc, char** argv) try {
    int port = argc > 1 ? std::stoi(argv[1]) : 45871;
    int threads = argc > 2 ? std::stoi(argv[2]) : 2;
    if (port < 0 || port > 65535 || threads < 1 || threads > 64 || argc > 3)
        throw std::runtime_error("usage: mwob-relay [port] [threads 1..64]");
    std::signal(SIGTERM, stop);
    std::signal(SIGINT, stop);
    serve(port, threads);
} catch (const std::exception& e) {
    std::cerr << e.what() << '\n';
    return 1;
}
