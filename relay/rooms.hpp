#pragma once
#include <cstdlib>
#include <fstream>
#include <tuple>
#include <utility>
#include <sstream>
#include <stdexcept>
#include <string>

template<class Table>
void load_rooms(Table& rooms) {
    auto add = [&](std::string key) {
        if (!key.empty() && key.back() == '\r') key.pop_back();
        if (key.size() != 32 || key.find_first_not_of("0123456789abcdef") != std::string::npos
            || !rooms.emplace(std::piecewise_construct,
                              std::forward_as_tuple(key), std::forward_as_tuple()).second)
            throw std::runtime_error("invalid or duplicate room");
    };
    std::string key;
    if (const char* path = std::getenv("MWOB_ROOMS_FILE")) {
        std::ifstream input(path);
        if (!input) throw std::runtime_error("cannot open MWOB_ROOMS_FILE");
        while (std::getline(input,key)) if (!key.empty()) add(key);
        if (input.bad()) throw std::runtime_error("room file read error");
    } else if (const char* raw = std::getenv("MWOB_ROOMS")) {
        std::istringstream input(raw);
        while (std::getline(input,key,',')) add(key);
    }
    if (rooms.empty()) throw std::runtime_error("set MWOB_ROOMS_FILE or MWOB_ROOMS");
}
