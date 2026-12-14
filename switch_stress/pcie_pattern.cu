// 并发 PCIe P2P 图案。聚合带宽 = 本轮全部字节 / 最慢那条流的 GPU 时间。
// 每条流用自己的 cuda event，公平性 = 本轮最慢流 / 最快流。
//
//   pcie_pattern --mode matrix --gpus 0,1,2,3 --dir write --seconds 6 --bytes 268435456
//   pcie_pattern --mode pairs  --map 0:4,1:5,2:6,3:7 --dir write --seconds 20
//   pcie_pattern --mode bidi   --map 0:4,1:5 --dir write --seconds 20
//   pcie_pattern --mode incast --src 0,1,2,3 --dst 4 --seconds 20
//   pcie_pattern --mode h2d    --gpus 0,1,2,3,4,5,6,7 --seconds 20 --bytes 67108864
//   pcie_pattern --mode d2h    --gpus 0,1,2,3,4,5,6,7 --seconds 20 --bytes 67108864
//
// 标准输出只有 SAMPLE / PAIR / DONE。错误在标准错误，退出码 2/3/4。

#include <cuda_runtime.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <sstream>
#include <string>
#include <vector>

enum Kind { KIND_PEER = 0, KIND_H2D = 1, KIND_D2H = 2 };

struct Flow {
    int src;
    int dst;
    int launch;
    Kind kind;
    void* srcBuf;
    void* dstBuf;
    void* hostBuf;
    size_t srcOff;
    size_t dstOff;
    cudaStream_t stream;
    cudaEvent_t ev0;
    cudaEvent_t ev1;
    cudaGraphExec_t graph;
    int graphCopies;
};

struct Mem {
    void* a;
    void* b;
    void* host;
    size_t cap;
};

static void ck(cudaError_t e, const char* what) {
    if (e == cudaSuccess) {
        return;
    }
    std::fprintf(stderr, "CUDA_FAIL %s %s\n", what, cudaGetErrorString(e));
    std::exit(2);
}

static void usage() {
    std::fprintf(stderr,
                 "usage: pcie_pattern --mode matrix|pairs|bidi|incast|h2d|d2h "
                 "[--gpus L] [--map a:b,c:d] [--src L] [--dst N] "
                 "[--dir write|read] [--seconds S] [--sample S] [--bytes N]\n");
}

static std::vector<int> parse_list(const std::string& s) {
    std::vector<int> v;
    std::stringstream ss(s);
    std::string item;
    while (std::getline(ss, item, ',')) {
        if (item.empty()) {
            continue;
        }
        v.push_back(std::atoi(item.c_str()));
    }
    return v;
}

static std::vector<std::pair<int, int>> parse_map(const std::string& s) {
    std::vector<std::pair<int, int>> v;
    std::stringstream ss(s);
    std::string item;
    while (std::getline(ss, item, ',')) {
        if (item.empty()) {
            continue;
        }
        std::string::size_type c = item.find(':');
        if (c == std::string::npos) {
            std::fprintf(stderr, "bad map token %s\n", item.c_str());
            std::exit(2);
        }
        v.push_back(std::make_pair(std::atoi(item.substr(0, c).c_str()),
                                   std::atoi(item.substr(c + 1).c_str())));
    }
    return v;
}

static double median_of(std::vector<double> v) {
    if (v.empty()) {
        return 0;
    }
    std::sort(v.begin(), v.end());
    size_t n = v.size();
    if (n % 2) {
        return v[n / 2];
    }
    return 0.5 * (v[n / 2 - 1] + v[n / 2]);
}

static void enable_peer(int a, int b) {
    ck(cudaSetDevice(a), "setDevice peer");
    cudaError_t e = cudaDeviceEnablePeerAccess(b, 0);
    if (e == cudaErrorPeerAccessAlreadyEnabled) {
        cudaGetLastError();
        return;
    }
    if (e != cudaSuccess) {
        std::fprintf(stderr, "PEER_FAIL %d %d %s\n", a, b, cudaGetErrorString(e));
        std::exit(4);
    }
}

static void* slot(Mem& m, int which, int dev, size_t bytes) {
    void** p = which == 0 ? &m.a : &m.b;
    if (*p && m.cap >= bytes) {
        return *p;
    }
    if (*p) {
        ck(cudaSetDevice(dev), "setDevice free");
        ck(cudaFree(*p), "free");
        *p = NULL;
    }
    ck(cudaSetDevice(dev), "setDevice malloc");
    ck(cudaMalloc(p, bytes), "malloc");
    ck(cudaMemset(*p, 0, bytes), "memset alloc");
    if (bytes > m.cap) {
        m.cap = bytes;
    }
    return *p;
}

static void* host_slot(Mem& m, size_t bytes) {
    if (m.host) {
        return m.host;
    }
    ck(cudaMallocHost(&m.host, bytes), "mallocHost");
    std::memset(m.host, 0, bytes);
    return m.host;
}

static void setup_events(Flow& f) {
    ck(cudaSetDevice(f.launch), "setDevice stream");
    ck(cudaStreamCreateWithFlags(&f.stream, cudaStreamNonBlocking), "stream");
    ck(cudaEventCreate(&f.ev0), "event0");
    ck(cudaEventCreate(&f.ev1), "event1");
    f.graph = NULL;
    f.graphCopies = 1;
}

static void enqueue(Flow& f, size_t bytes);

static void capture_graph(Flow& f, size_t bytes) {
    const int copies = 32;
    ck(cudaSetDevice(f.launch), "capture dev");
    ck(cudaStreamBeginCapture(f.stream, cudaStreamCaptureModeGlobal), "begin capture");
    for (int i = 0; i < copies; i++) {
        enqueue(f, bytes);
    }
    cudaGraph_t graph = NULL;
    ck(cudaStreamEndCapture(f.stream, &graph), "end capture");
    ck(cudaGraphInstantiate(&f.graph, graph, static_cast<unsigned long long>(0)), "instantiate");
    ck(cudaGraphDestroy(graph), "destroy graph");
    f.graphCopies = copies;
}

static void enqueue(Flow& f, size_t bytes) {
    ck(cudaSetDevice(f.launch), "setDevice enqueue");
    char* srcp = f.srcBuf ? (char*)f.srcBuf + f.srcOff : NULL;
    char* dstp = f.dstBuf ? (char*)f.dstBuf + f.dstOff : NULL;
    char* host_src = f.hostBuf ? (char*)f.hostBuf + f.srcOff : NULL;
    char* host_dst = f.hostBuf ? (char*)f.hostBuf + f.dstOff : NULL;
    if (f.kind == KIND_PEER) {
        ck(cudaMemcpyAsync(dstp, srcp, bytes, cudaMemcpyDeviceToDevice, f.stream), "peer");
    } else if (f.kind == KIND_H2D) {
        ck(cudaMemcpyAsync(dstp, host_src, bytes, cudaMemcpyHostToDevice, f.stream), "h2d");
    } else {
        ck(cudaMemcpyAsync(host_dst, srcp, bytes, cudaMemcpyDeviceToHost, f.stream), "d2h");
    }
}

static const unsigned char PAT = 0xA5;

static void paint(Flow& f, size_t bytes) {
    if (f.kind == KIND_H2D) {
        std::memset((char*)f.hostBuf + f.srcOff, PAT, bytes);
        return;
    }
    ck(cudaSetDevice(f.src), "paint src");
    ck(cudaMemset((char*)f.srcBuf + f.srcOff, PAT, bytes), "paint memset");
    ck(cudaDeviceSynchronize(), "paint sync");
}

static void mismatch(int gpu, size_t off, unsigned got) {
    std::fprintf(stderr, "DATA_MISMATCH gpu=%d off=%zu got=%u\n", gpu, off, got);
    std::exit(3);
}

static void check(Flow& f, size_t bytes) {
    if (f.kind == KIND_D2H) {
        const unsigned char* p = (const unsigned char*)f.hostBuf + f.dstOff;
        for (size_t i = 0; i < bytes; i++) {
            if (p[i] != PAT) {
                mismatch(f.dst, i, p[i]);
            }
        }
        return;
    }
    const size_t chunk = 8ull << 20;
    std::vector<unsigned char> host(std::min(chunk, bytes));
    ck(cudaSetDevice(f.dst), "check dst");
    for (size_t off = 0; off < bytes; off += chunk) {
        size_t n = std::min(chunk, bytes - off);
        ck(cudaMemcpy(host.data(), (char*)f.dstBuf + f.dstOff + off, n, cudaMemcpyDeviceToHost), "check d2h");
        for (size_t i = 0; i < n; i++) {
            if (host[i] != PAT) {
                mismatch(f.dst, f.dstOff + off + i, host[i]);
            }
        }
    }
}

struct Window {
    double wall_gbs;
    double flow_min;
    double flow_max;
    double fair;
};

static Window one_window(std::vector<Flow>& flows, int reps, size_t bytes) {
    for (size_t i = 0; i < flows.size(); i++) {
        ck(cudaSetDevice(flows[i].launch), "arm dev");
        ck(cudaEventRecord(flows[i].ev0, flows[i].stream), "ev0");
        for (int r = 0; r < reps; r++) {
            if (flows[i].graph) {
                ck(cudaGraphLaunch(flows[i].graph, flows[i].stream), "graph");
            } else {
                enqueue(flows[i], bytes);
            }
        }
        ck(cudaEventRecord(flows[i].ev1, flows[i].stream), "ev1");
    }
    for (size_t i = 0; i < flows.size(); i++) {
        ck(cudaSetDevice(flows[i].launch), "sync dev");
        ck(cudaStreamSynchronize(flows[i].stream), "sync");
    }

    double max_s = 0;
    double min_rate = 1e300;
    double max_rate = 0;
    double total = 0;
    for (size_t i = 0; i < flows.size(); i++) {
        float ms = 0;
        ck(cudaSetDevice(flows[i].launch), "elapsed dev");
        ck(cudaEventElapsedTime(&ms, flows[i].ev0, flows[i].ev1), "elapsed");
        double sec = std::max(1e-9, (double)ms / 1e3);
        int copies = flows[i].graphCopies > 0 ? flows[i].graphCopies : 1;
        double moved = (double)bytes * (double)copies * (double)reps;
        double rate = moved / sec;
        min_rate = std::min(min_rate, rate);
        max_rate = std::max(max_rate, rate);
        max_s = std::max(max_s, sec);
        total += moved;
    }
    Window w;
    w.wall_gbs = (total / max_s) / 1e9;
    w.flow_min = min_rate / 1e9;
    w.flow_max = max_rate / 1e9;
    w.fair = (max_rate > 0) ? (min_rate / max_rate) : 0;
    return w;
}

struct Summary {
    double agg_min;
    double agg_med;
    double agg_max;
    double fair_med;
    int samples;
};

static Summary run_seconds(std::vector<Flow>& flows, double seconds, double sample_s, size_t bytes, bool do_verify) {
    if (flows.empty()) {
        std::fprintf(stderr, "no flows\n");
        std::exit(2);
    }
    if (do_verify) {
        for (size_t i = 0; i < flows.size(); i++) {
            paint(flows[i], bytes);
        }
    }
    for (size_t i = 0; i < flows.size(); i++) {
        capture_graph(flows[i], bytes);
    }
    int copies = flows[0].graphCopies > 0 ? flows[0].graphCopies : 1;
    Window probe = one_window(flows, 1, bytes);
    double probe_bytes = (double)bytes * (double)copies * (double)flows.size();
    double probe_t = probe_bytes / std::max(1e-9, probe.wall_gbs * 1e9);
    int reps = 2;
    if (probe_t > 1e-6) {
        reps = (int)(2.0 * sample_s / probe_t);
    }
    if (reps < 1) {
        reps = 1;
    }
    if (reps > 4096) {
        reps = 4096;
    }

    std::vector<double> walls;
    std::vector<double> fairs;
    auto t0 = std::chrono::steady_clock::now();
    while (true) {
        double elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
        if (!walls.empty() && elapsed >= seconds) {
            break;
        }
        if (walls.size() > 100000) {
            break;
        }
        Window w = one_window(flows, reps, bytes);
        walls.push_back(w.wall_gbs);
        fairs.push_back(w.fair);
        std::printf("SAMPLE wall_GBps=%.3f flow_min_GBps=%.3f flow_max_GBps=%.3f fair=%.3f\n",
                    w.wall_gbs, w.flow_min, w.flow_max, w.fair);
        std::fflush(stdout);
        elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
        if (elapsed >= seconds) {
            break;
        }
    }
    if (do_verify) {
        for (size_t i = 0; i < flows.size(); i++) {
            check(flows[i], bytes);
        }
        std::printf("VERIFY flows=%zu bytes=%zu ok\n", flows.size(), bytes);
        std::fflush(stdout);
    }
    Summary s;
    s.samples = (int)walls.size();
    s.agg_min = *std::min_element(walls.begin(), walls.end());
    s.agg_max = *std::max_element(walls.begin(), walls.end());
    s.agg_med = median_of(walls);
    s.fair_med = median_of(fairs);
    return s;
}

static void print_done(const char* mode, const char* dir, const char* kind, const Summary& s, double flow_min, double flow_max) {
    std::printf("DONE mode=%s dir=%s kind=%s samples=%d agg_min=%.3f agg_med=%.3f agg_max=%.3f flow_min=%.3f flow_max=%.3f fair=%.3f\n",
                mode, dir, kind, s.samples, s.agg_min, s.agg_med, s.agg_max, flow_min, flow_max, s.fair_med);
    std::fflush(stdout);
}

static int launch_of(int src, int dst, const std::string& dir) {
    return dir == "read" ? dst : src;
}

int main(int argc, char** argv) {
    std::string mode, map, srcs, gpus, dir = "write";
    int dst = -1;
    double seconds = 10;
    double sample_s = 5;
    size_t bytes = 256ull << 20;

    for (int i = 1; i < argc; i++) {
        std::string a = argv[i];
        if (i + 1 >= argc) {
            usage();
            return 2;
        }
        std::string v = argv[++i];
        if (a == "--mode") {
            mode = v;
        } else if (a == "--map") {
            map = v;
        } else if (a == "--src") {
            srcs = v;
        } else if (a == "--dst") {
            dst = std::atoi(v.c_str());
        } else if (a == "--gpus") {
            gpus = v;
        } else if (a == "--dir") {
            dir = v;
        } else if (a == "--seconds") {
            seconds = std::atof(v.c_str());
        } else if (a == "--sample") {
            sample_s = std::atof(v.c_str());
        } else if (a == "--bytes") {
            bytes = (size_t)std::strtoull(v.c_str(), NULL, 10);
        } else {
            std::fprintf(stderr, "unknown arg %s\n", a.c_str());
            usage();
            return 2;
        }
    }
    if (mode.empty() || (dir != "write" && dir != "read") || bytes == 0 || seconds <= 0) {
        usage();
        return 2;
    }
    std::setvbuf(stdout, NULL, _IONBF, 0);

    int ndev = 0;
    ck(cudaGetDeviceCount(&ndev), "getDeviceCount");
    std::vector<Mem> mem((size_t)ndev);

    auto check_dev = [&](int d) {
        if (d < 0 || d >= ndev) {
            std::fprintf(stderr, "GPU %d out of range (count %d)\n", d, ndev);
            std::exit(2);
        }
    };

    auto make_peer = [&](int s, int d) {
        check_dev(s);
        check_dev(d);
        enable_peer(s, d);
        enable_peer(d, s);
        Flow f;
        std::memset(&f, 0, sizeof(f));
        f.src = s;
        f.dst = d;
        f.launch = launch_of(s, d, dir);
        f.kind = KIND_PEER;
        f.srcBuf = slot(mem[(size_t)s], 0, s, bytes);
        f.dstBuf = slot(mem[(size_t)d], 1, d, bytes);
        setup_events(f);
        return f;
    };

    if (mode == "matrix") {
        std::vector<int> gs = parse_list(gpus);
        if (gs.size() < 2) {
            std::fprintf(stderr, "matrix needs >=2 gpus\n");
            return 2;
        }
        std::vector<double> rates;
        for (size_t i = 0; i < gs.size(); i++) {
            for (size_t j = 0; j < gs.size(); j++) {
                if (i == j) {
                    continue;
                }
                std::vector<Flow> flows;
                flows.push_back(make_peer(gs[i], gs[j]));
                std::printf("PAIR_BEGIN %d->%d dir=%s\n", gs[i], gs[j], dir.c_str());
                std::fflush(stdout);
                Summary sum = run_seconds(flows, seconds, std::min(sample_s, seconds), bytes, true);
                rates.push_back(sum.agg_med);
                std::printf("PAIR %d->%d dir=%s GBps=%.3f\n", gs[i], gs[j], dir.c_str(), sum.agg_med);
                std::fflush(stdout);
                ck(cudaSetDevice(flows[0].launch), "destroy dev");
                if (flows[0].graph) {
                    cudaGraphExecDestroy(flows[0].graph);
                }
                cudaStreamDestroy(flows[0].stream);
                cudaEventDestroy(flows[0].ev0);
                cudaEventDestroy(flows[0].ev1);
            }
        }
        Summary done;
        done.samples = (int)rates.size();
        done.agg_min = *std::min_element(rates.begin(), rates.end());
        done.agg_max = *std::max_element(rates.begin(), rates.end());
        done.agg_med = median_of(rates);
        done.fair_med = (done.agg_max > 0) ? (done.agg_min / done.agg_max) : 0;
        print_done("matrix", dir.c_str(), "serial", done, done.agg_min, done.agg_max);
        return 0;
    }

    std::vector<Flow> flows;
    if (mode == "pairs" || mode == "bidi") {
        std::vector<std::pair<int, int>> m = parse_map(map);
        for (size_t i = 0; i < m.size(); i++) {
            flows.push_back(make_peer(m[i].first, m[i].second));
            if (mode == "bidi") {
                flows.push_back(make_peer(m[i].second, m[i].first));
            }
        }
    } else if (mode == "incast") {
        std::vector<int> ss = parse_list(srcs);
        check_dev(dst);
        if (ss.empty()) {
            std::fprintf(stderr, "incast needs --src\n");
            return 2;
        }
        size_t span = bytes * ss.size();
        void* big = slot(mem[(size_t)dst], 1, dst, span);
        for (size_t i = 0; i < ss.size(); i++) {
            Flow f = make_peer(ss[i], dst);
            f.dstBuf = big;
            f.dstOff = bytes * i;
            flows.push_back(f);
        }
    } else if (mode == "h2d" || mode == "d2h") {
        std::vector<int> gs = parse_list(gpus);
        for (size_t i = 0; i < gs.size(); i++) {
            int g = gs[i];
            check_dev(g);
            Flow f;
            std::memset(&f, 0, sizeof(f));
            f.launch = g;
            f.kind = mode == "h2d" ? KIND_H2D : KIND_D2H;
            f.hostBuf = host_slot(mem[(size_t)g], bytes);
            if (f.kind == KIND_H2D) {
                f.src = -1;
                f.dst = g;
                f.dstBuf = slot(mem[(size_t)g], 0, g, bytes);
            } else {
                f.src = g;
                f.dst = g;
                f.srcBuf = slot(mem[(size_t)g], 0, g, bytes);
            }
            setup_events(f);
            flows.push_back(f);
        }
    } else {
        usage();
        return 2;
    }

    std::printf("BEGIN mode=%s dir=%s flows=%zu\n", mode.c_str(), dir.c_str(), flows.size());
    std::fflush(stdout);
    Summary sum = run_seconds(flows, seconds, std::min(sample_s, seconds), bytes, true);
    print_done(mode.c_str(), dir.c_str(), "concurrent", sum, sum.agg_min, sum.agg_max);
    return 0;
}
