// clang++ -std=c++17 -O3 replay.cpp -o replay
// replay TRACE.csv START_NS END_NS > alternatives.csv
//
// One worker, one image, one cold cache per configuration. Select by start
// time in [START_NS, END_NS), without warming from earlier rows. The recorder
// emits on completion, so replay in stable start order. Treat each request as
// indivisible relative to other requests, visiting its lines in offset order.
//
// capacity_bytes budgets decoded payload alone. Real implementations also
// need tags and bookkeeping. On an admitted read miss, decode a whole line
// even for a partial read. extra_read_bytes counts the unrequested portion.
// Larger lines than the actual codec block can require extra backend work.
// All policies consult the cache and promote hits. le64k bypasses admission
// for requests over 64 KiB. none only caches data from complete writes.
// Every overlapping write invalidates the old line, including on failure.
// complete then repopulates only fully overwritten lines on success. Never
// infer the untouched bytes of a partial write or assume writeback savings.
//
// Request counts and bytes cover successful nonempty operations. errors
// counts failed operations independently. repeat_bytes counts exactly the
// bytes read previously since their latest write, regardless of cache size.
// hit_bytes includes partial_hit_bytes from partially served requests.
// avoided_ns sums original elapsed time only for fully served reads. This
// optimistic ceiling includes lock waits, can overlap other requests, and
// charges nothing for cache work. It cannot predict end-to-end speedup.

#include <algorithm>
#include <array>
#include <charconv>
#include <cstddef>
#include <cstdint>
#include <fstream>
#include <iostream>
#include <iterator>
#include <limits>
#include <map>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>
#include <vector>

namespace {
using U64 = std::uint64_t;
constexpr U64 KiB = 1024, MiB = 1024 * KiB;
constexpr U64 maximum = std::numeric_limits<U64>::max();

struct Request {
    U64 start, offset, length, elapsed;
    bool write, failed;
};

template<class T = U64>
T decimal(std::string_view text) {
    if (text.empty()) throw std::runtime_error("missing decimal field");
    T value{};
    const char *end = text.data() + text.size();
    auto result = std::from_chars(text.data(), end, value);
    if (result.ec != std::errc{} || result.ptr != end)
        throw std::runtime_error("invalid decimal field");
    return value;
}

Request parse(std::string_view row) {
    auto take = [&row]() {
        auto comma = row.find(',');
        if (comma == row.npos) throw std::runtime_error("unexpected trace field count");
        auto field = row.substr(0, comma);
        row.remove_prefix(comma + 1);
        return field;
    };
    U64 start = decimal(take());
    auto op = take();
    U64 offset = decimal(take());
    U64 length = decimal(take());
    int error = decimal<int>(take());
    U64 elapsed = decimal(row);
    if (op != "R" && op != "W") throw std::runtime_error("expected R or W");
    if (length > maximum - offset) throw std::runtime_error("request range overflow");
    return {start, offset, length, elapsed, op == "W", error != 0};
}

std::vector<Request> load(const char *path, U64 begin, U64 end) {
    if (begin >= end) throw std::runtime_error("START_NS must precede END_NS");
    std::ifstream stream(path);
    if (!stream) throw std::runtime_error("cannot open trace");
    std::vector<Request> trace;
    std::string line;
    std::size_t number = 0;
    while (std::getline(stream, line)) {
        ++number;
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (number == 1) {
            if (line != "start_ns,op,offset,length,error,elapsed_ns")
                throw std::runtime_error("unexpected trace header");
            continue;
        }
        try {
            auto request = parse(line);
            if (begin <= request.start && request.start < end) trace.push_back(request);
        } catch (const std::runtime_error &e) {
            throw std::runtime_error("trace row " + std::to_string(number) + ": " + e.what());
        }
    }
    if (stream.bad() || !stream.eof()) throw std::runtime_error("trace read failed");
    if (trace.empty()) throw std::runtime_error("no trace records in selected interval");
    std::stable_sort(trace.begin(), trace.end(),
                     [](const Request &a, const Request &b) { return a.start < b.start; });
    return trace;
}

struct Totals {
    U64 reads = 0, read_bytes = 0, read_ns = 0, writes = 0, write_bytes = 0;
    U64 errors = 0, repeat_bytes = 0;
};

void add(U64 &sum, U64 n) {
    if (n > maximum - sum) throw std::runtime_error("trace totals overflow");
    sum += n;
}

Totals summarize(const std::vector<Request> &trace) {
    // Disjoint half-open intervals of previously read bytes. Cut out each
    // request, preserving both possible tails. Reinsert only successful reads.
    std::map<U64, U64> seen;
    Totals t;
    U64 rounded = 0;
    for (const auto &r : trace) {
        t.errors += r.failed;
        if (!r.length || (r.failed && !r.write)) continue;
        // Bound the sum of all line fills, including both boundary lines.
        add(rounded, r.length);
        add(rounded, 2 * (128 * KiB - 1));
        const U64 lo = r.offset, hi = lo + r.length;
        auto it = seen.lower_bound(lo);
        if (it != seen.begin() && std::prev(it)->second > lo) --it;
        while (it != seen.end() && it->first < hi) {
            const U64 left = it->first, right = it->second;
            it = seen.erase(it);
            if (!r.write) t.repeat_bytes += std::min(right, hi) - std::max(left, lo);
            if (left < lo) seen.emplace(left, lo);
            if (right > hi) seen.emplace(hi, right);
        }
        if (!r.write) {
            seen.emplace(lo, hi);
            ++t.reads;
            add(t.read_bytes, r.length);
            add(t.read_ns, r.elapsed);
        } else if (!r.failed) {
            ++t.writes;
            add(t.write_bytes, r.length);
        }
    }
    return t;
}

struct Results {
    U64 full = 0, partial = 0, full_bytes = 0, partial_bytes = 0, avoided_ns = 0;
    U64 read_fill = 0, extra_read = 0, write_fill = 0, invalidations = 0, evictions = 0;
};

// Store only line numbers, biased by one so zero means empty. Each small
// contiguous set has the MRU entry first, any unused entries at the end.
// Fixed associativities let the compiler unroll the lookup and short moves.
template<std::size_t Ways>
struct Set {
    std::array<U64, Ways> tags{};

    std::size_t find(U64 tag) const {
        for (std::size_t i = 0; i < Ways; ++i)
            if (tags[i] == tag) return i;
        return Ways;
    }

    void remove(std::size_t i) {
        for (; i + 1 < Ways; ++i) tags[i] = tags[i + 1];
        tags.back() = 0;
    }

    void promote(U64 tag, std::size_t i, Results &stats) {
        if (i == Ways) {
            stats.evictions += tags.back() != 0;
            --i;
        }
        for (; i > 0; --i) tags[i] = tags[i - 1];
        tags[0] = tag;
    }
};

struct Policy {
    const char *name;
    U64 admit_through;
    bool fill_writes;
};

template<std::size_t Ways>
Results simulate(const std::vector<Request> &trace, U64 capacity, unsigned shift, Policy policy) {
    const U64 line = U64{1} << shift;
    const U64 set_count = (capacity >> shift) / Ways;
    std::vector<Set<Ways>> sets(set_count);
    Results stats;
    for (const auto &r : trace) {
        if (!r.length || (r.failed && !r.write)) continue;
        U64 id = r.offset >> shift;
        U64 room = line - (r.offset & (line - 1));
        U64 remaining = r.length, hits = 0;
        const bool admit = r.length <= policy.admit_through;
        do {
            const U64 count = std::min(room, remaining);
            // Sizes and associativities are powers of two. Consecutive
            // lines map to consecutive sets without a division per probe.
            Set<Ways> &set = sets[id & (set_count - 1)];
            const U64 tag = id + 1;
            const auto pos = set.find(tag);
            if (r.write) {
                stats.invalidations += pos != Ways;
                if (policy.fill_writes && !r.failed && count == line) {
                    // Replacing in place is remove + insert at MRU.
                    set.promote(tag, pos, stats);
                    stats.write_fill += line;
                } else if (pos != Ways) {
                    set.remove(pos);
                }
            } else if (pos != Ways) {
                hits += count;
                set.promote(tag, pos, stats);
            } else if (admit) {
                set.promote(tag, pos, stats);
                stats.read_fill += line;
                stats.extra_read += line - count;
            }
            remaining -= count;
            room = line;
            ++id;
        } while (remaining);
        if (r.write) continue;
        if (hits == r.length) {
            ++stats.full;
            stats.full_bytes += hits;
            stats.avoided_ns += r.elapsed;
        } else if (hits) {
            ++stats.partial;
            stats.partial_bytes += hits;
        }
    }
    return stats;
}

void emit(U64 capacity, U64 line, std::size_t ways, Policy p, const Totals &t, const Results &s) {
    const U64 hits = s.full_bytes + s.partial_bytes;
    std::cout << capacity << ',' << line << ',' << ways << ',' << p.name << ','
              << (p.fill_writes ? "complete" : "invalidate") << ','
              << t.reads << ',' << t.read_bytes << ',' << t.read_ns << ','
              << t.writes << ',' << t.write_bytes << ',' << t.errors << ',' << t.repeat_bytes << ','
              << s.full << ',' << s.partial << ',' << t.reads - s.full - s.partial << ','
              << hits << ',' << t.read_bytes - hits << ',' << s.full_bytes << ',' << s.partial_bytes << ','
              << s.avoided_ns << ',' << s.read_fill << ',' << s.extra_read << ',' << s.write_fill << ','
              << s.invalidations << ',' << s.evictions << '\n';
}

template<std::size_t Ways>
void sweep(const std::vector<Request> &trace, const Totals &t, U64 capacity, unsigned shift) {
    constexpr Policy policies[] = {
        {"all", maximum, false}, {"all", maximum, true},
        {"le64k", 64 * KiB, false}, {"le64k", 64 * KiB, true},
        {"none", 0, true}
    };
    for (auto p : policies)
        emit(capacity, U64{1} << shift, Ways, p, t, simulate<Ways>(trace, capacity, shift, p));
}
} // namespace

int main(int argc, char **argv) {
    if (argc != 4) {
        std::cerr << "usage: replay TRACE.csv START_NS END_NS\n";
        return 2;
    }
    try {
        const auto trace = load(argv[1], decimal(argv[2]), decimal(argv[3]));
        const Totals totals = summarize(trace);
        std::cout << "capacity_bytes,line_bytes,ways,read_policy,write_policy,reads,read_bytes,read_ns,"
                     "writes,write_bytes,errors,repeat_bytes,full_hit_reads,partial_hit_reads,full_miss_reads,"
                     "hit_bytes,miss_bytes,full_hit_bytes,partial_hit_bytes,avoided_ns,read_fill_bytes,"
                     "extra_read_bytes,write_fill_bytes,invalidations,evictions\n";
        emit(0, 0, 0, {"none", 0, false}, totals, {});
        for (U64 capacity = MiB; capacity <= 1024 * MiB; capacity *= 2) {
            for (unsigned shift = 12; shift <= 17; ++shift) {
                sweep<1>(trace, totals, capacity, shift);
                sweep<2>(trace, totals, capacity, shift);
                sweep<4>(trace, totals, capacity, shift);
                sweep<8>(trace, totals, capacity, shift);
            }
        }
        if (!std::cout.flush()) throw std::runtime_error("cannot write replay results");
        return 0;
    } catch (const std::exception &e) {
        std::cerr << "replay: " << e.what() << '\n';
        return 1;
    }
}
