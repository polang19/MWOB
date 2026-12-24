// Local protocol test fixture. No external brokers or application data.
#include <librdkafka/rdkafka.h>
#include <librdkafka/rdkafka_mock.h>
#include <iostream>
#include <string>
#include <chrono>

int main() {
    const char* topic = "mwob.session.v1";
    auto* owner = rd_kafka_new(RD_KAFKA_PRODUCER, nullptr, nullptr, 0);
    if (!owner) return 1;
    auto* cluster = rd_kafka_mock_cluster_new(owner, 1);
    if (!cluster || rd_kafka_mock_topic_create(cluster,topic,1,1)) return 2;
    auto* conf = rd_kafka_conf_new();
    rd_kafka_conf_set(conf,"bootstrap.servers",rd_kafka_mock_cluster_bootstraps(cluster),nullptr,0);
    auto* consumer = rd_kafka_new(RD_KAFKA_CONSUMER,conf,nullptr,0);
    if (!consumer) return 3;
    auto* t = rd_kafka_topic_new(consumer,topic,nullptr);
    if (!t || rd_kafka_consume_start(t,0,RD_KAFKA_OFFSET_BEGINNING)) return 4;
    std::cout << rd_kafka_mock_cluster_bootstraps(cluster) << std::endl;
    auto end = std::chrono::steady_clock::now()+std::chrono::seconds(45);
    while (std::chrono::steady_clock::now()<end) {
        auto* m = rd_kafka_consume(t,0,200);
        if (!m) continue;
        if (!m->err) std::cout << std::string(static_cast<char*>(m->payload),m->len) << std::endl;
        rd_kafka_message_destroy(m);
    }
    rd_kafka_consume_stop(t,0);
    rd_kafka_topic_destroy(t);
    rd_kafka_destroy(consumer);
    rd_kafka_mock_cluster_destroy(cluster);
    rd_kafka_destroy(owner);
}
