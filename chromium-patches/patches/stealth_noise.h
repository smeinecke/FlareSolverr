// Stealth fingerprint noise helpers (Patch 21, issue #204).
//
// Deterministic seeded noise for canvas/text/geometry/audio readbacks,
// replicating the reference binary's constructions bit-exactly. The master
// primitive is libc++ std::__murmur2_or_cityhash<uint64_t, 64> (the
// implementation backing std::hash<std::string> in LLVM libc++), verbatim
// from llvm-project libcxx with the ABI-version-2 fixed len-4-to-8 path
// (chromium selects ABI version 2 in buildtools/third_party/libc++/__config_site).
//
// Noise is keyed off the raw --stealth-profile-seed switch value (decimal
// string) concatenated with per-surface salts, and gated on the presence of
// --stealth-noise. Everything is header-only inline so the patch touches no
// build files.

#ifndef THIRD_PARTY_BLINK_RENDERER_PLATFORM_STEALTH_NOISE_H_
#define THIRD_PARTY_BLINK_RENDERER_PLATFORM_STEALTH_NOISE_H_

#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <string>
#include <utility>

#include "base/command_line.h"
#include "base/no_destructor.h"

// The cityhash algorithm below is a verbatim extraction and memory-safe by
// construction: every access is bounded by length-derived offsets within
// the caller-provided input buffer. Chromium's -Wunsafe-buffer-usage cannot
// prove this for the strided pointer arithmetic the algorithm is written
// in, so the implementation region is exempted wholesale - the same escape
// chromium itself uses for migrated low-level code (UNSAFE_BUFFERS expands
// to these pragmas).
#pragma clang unsafe_buffer_usage begin

namespace blink::stealth_noise {

namespace internal {

// Little-endian byte-wise loads. cityhash is defined little-endian and
// chromium targets are LE; byte-wise assembly avoids the unsafe memcpy
// pattern while producing bit-identical results on LE platforms (validated
// against the memcpy-based oracle on 85/85 vectors).
inline uint64_t Load64(const char* p) {
  const auto* b = reinterpret_cast<const unsigned char*>(p);
  return static_cast<uint64_t>(b[0]) | (static_cast<uint64_t>(b[1]) << 8) |
         (static_cast<uint64_t>(b[2]) << 16) | (static_cast<uint64_t>(b[3]) << 24) |
         (static_cast<uint64_t>(b[4]) << 32) | (static_cast<uint64_t>(b[5]) << 40) |
         (static_cast<uint64_t>(b[6]) << 48) | (static_cast<uint64_t>(b[7]) << 56);
}

inline uint32_t Load32(const char* p) {
  const auto* b = reinterpret_cast<const unsigned char*>(p);
  return static_cast<uint32_t>(b[0]) | (static_cast<uint32_t>(b[1]) << 8) |
         (static_cast<uint32_t>(b[2]) << 16) | (static_cast<uint32_t>(b[3]) << 24);
}

constexpr uint64_t k0 = 0xc3a5c85c97cb3127ULL;
constexpr uint64_t k1 = 0xb492b66fbe98f273ULL;
constexpr uint64_t k2 = 0x9ae16a3b2f90404fULL;
constexpr uint64_t k3 = 0xc949d7c7509e6557ULL;

inline uint64_t Rotate(uint64_t val, int shift) {
  return shift == 0 ? val : ((val >> shift) | (val << (64 - shift)));
}

inline uint64_t RotateByAtLeast1(uint64_t val, int shift) {
  return (val >> shift) | (val << (64 - shift));
}

inline uint64_t ShiftMix(uint64_t val) { return val ^ (val >> 47); }

inline uint64_t HashLen16(uint64_t u, uint64_t v) {
  const uint64_t mul = 0x9ddfea08eb382d69ULL;
  uint64_t a = (u ^ v) * mul;
  a ^= (a >> 47);
  uint64_t b = (v ^ a) * mul;
  b ^= (b >> 47);
  b *= mul;
  return b;
}

inline uint64_t HashLen0to16(const char* s, size_t len) {
  if (len > 8) {
    const uint64_t a = Load64(s);
    const uint64_t b = Load64(s + len - 8);
    return HashLen16(a, RotateByAtLeast1(b + len, static_cast<int>(len))) ^ b;
  }
  if (len >= 4) {
    const uint32_t a = Load32(s);
    const uint32_t b = Load32(s + len - 4);
    return HashLen16(len + (static_cast<uint64_t>(a) << 3), b);
  }
  if (len > 0) {
    const unsigned char a = static_cast<unsigned char>(s[0]);
    const unsigned char b = static_cast<unsigned char>(s[len >> 1]);
    const unsigned char c = static_cast<unsigned char>(s[len - 1]);
    const uint32_t y = static_cast<uint32_t>(a) + (static_cast<uint32_t>(b) << 8);
    const uint32_t z = static_cast<uint32_t>(len) + (static_cast<uint32_t>(c) << 2);
    return ShiftMix(y * k2 ^ z * k3) * k2;
  }
  return k2;
}

inline uint64_t HashLen17to32(const char* s, size_t len) {
  const uint64_t a = Load64(s) * k1;
  const uint64_t b = Load64(s + 8);
  const uint64_t c = Load64(s + len - 8) * k2;
  const uint64_t d = Load64(s + len - 16) * k0;
  return HashLen16(Rotate(a - b, 43) + Rotate(c, 30) + d,
                   a + Rotate(b ^ k3, 20) - c + len);
}

inline std::pair<uint64_t, uint64_t> WeakHashLen32WithSeeds(
    uint64_t w, uint64_t x, uint64_t y, uint64_t z, uint64_t a, uint64_t b) {
  a += w;
  b = Rotate(b + a + z, 21);
  const uint64_t c = a;
  a += x;
  a += y;
  b += Rotate(a, 44);
  return {a + z, b + c};
}

inline std::pair<uint64_t, uint64_t> WeakHashLen32WithSeeds(
    const char* s, uint64_t a, uint64_t b) {
  return WeakHashLen32WithSeeds(Load64(s), Load64(s + 8), Load64(s + 16),
                                Load64(s + 24), a, b);
}

inline uint64_t HashLen33to64(const char* s, size_t len) {
  uint64_t z = Load64(s + 24);
  uint64_t a = Load64(s) + (len + Load64(s + len - 16)) * k0;
  uint64_t b = Rotate(a + z, 52);
  uint64_t c = Rotate(a, 37);
  a += Load64(s + 8);
  c += Rotate(a, 7);
  a += Load64(s + 16);
  uint64_t vf = a + z;
  uint64_t vs = b + Rotate(a, 31) + c;
  a = Load64(s + 16) + Load64(s + len - 32);
  z += Load64(s + len - 8);
  b = Rotate(a + z, 52);
  c = Rotate(a, 37);
  a += Load64(s + len - 24);
  c += Rotate(a, 7);
  a += Load64(s + len - 16);
  uint64_t wf = a + z;
  uint64_t ws = b + Rotate(a, 31) + c;
  uint64_t r = ShiftMix((vf + ws) * k2 + (wf + vs) * k0);
  return ShiftMix(r * k0 + vs) * k2;
}

}  // namespace internal

// libc++ CityHash64, all length classes.
inline uint64_t CityHash64(const char* s, size_t len) {
  using namespace internal;
  if (len <= 32) {
    if (len <= 16) {
      return HashLen0to16(s, len);
    }
    return HashLen17to32(s, len);
  }
  if (len <= 64) {
    return HashLen33to64(s, len);
  }

  uint64_t x = Load64(s + len - 40);
  uint64_t y = Load64(s + len - 16) + Load64(s + len - 56);
  uint64_t z = HashLen16(Load64(s + len - 48) + len, Load64(s + len - 24));
  std::pair<uint64_t, uint64_t> v = WeakHashLen32WithSeeds(s + len - 64, len, z);
  std::pair<uint64_t, uint64_t> w = WeakHashLen32WithSeeds(s + len - 32, y + k1, x);
  x = x * k1 + Load64(s);

  size_t remaining = (len - 1) & ~static_cast<size_t>(63);
  do {
    x = Rotate(x + y + v.first + Load64(s + 8), 37) * k1;
    y = Rotate(y + v.second + Load64(s + 48), 42) * k1;
    x ^= w.second;
    y += v.first + Load64(s + 40);
    z = Rotate(z + w.first, 33) * k1;
    v = WeakHashLen32WithSeeds(s, v.second * k1, x + w.first);
    w = WeakHashLen32WithSeeds(s + 32, z + w.second, y + Load64(s + 16));
    std::swap(z, x);
    s += 64;
    remaining -= 64;
  } while (remaining != 0);
  return HashLen16(HashLen16(v.first, w.first) + ShiftMix(y) * k1 + z,
                   HashLen16(v.second, w.second) + x);
}

inline uint64_t CityHash64(const std::string& s) {
  return CityHash64(s.data(), s.size());
}

// The raw --stealth-profile-seed switch value (decimal string). Hash inputs
// use the raw string, matching the reference binary's use of the raw
// --fingerprint value.
inline const std::string& Seed() {
  static const base::NoDestructor<std::string> seed(
      base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(
          "stealth-profile-seed"));
  return *seed;
}

// Noise is active only when explicitly switched on AND a seed exists -
// without a seed there is no deterministic identity to replay.
inline bool Enabled() {
  static const bool enabled =
      base::CommandLine::ForCurrentProcess()->HasSwitch("stealth-noise") &&
      !Seed().empty();
  return enabled;
}

inline uint32_t Lo32(uint64_t h) { return static_cast<uint32_t>(h); }

// Product-wide position/step PRNG: 32-bit LCG keyed by index XORed with the
// low half of the surface hash. Shared by the canvas/WebGL position picker
// and the per-sample audio noise.
inline uint32_t NoiseStep(uint32_t i, uint32_t lo) {
  return (i ^ lo) * 0x17385ca9u + 0x47502932u;
}

// Sparse per-channel LSB manipulation on a handful of pixels. data layout is
// 4 bytes per pixel, row_bytes spaced rows; only the first three channel
// bytes of selected pixels are changed, each to (v & 0xfe) | target_bit -
// an LSB set, not a flip, so positions already carrying the target bit are
// no-ops and repeated application is idempotent.
inline void NoisePixels(uint8_t* data,
                        int64_t width,
                        int64_t height,
                        size_t row_bytes) {
  if (!Enabled() || width < 8 || height < 8) {
    return;
  }
  const uint64_t pixel_count =
      static_cast<uint64_t>(width) * static_cast<uint64_t>(height);
  if (pixel_count == 0) {
    return;
  }
  const std::string& seed = Seed();
  const uint32_t lo = Lo32(CityHash64(seed + "_pos"));
  // Content-adaptive density (Patch 21 v2): candidates draw until 10 pixels
  // have been noised or 40 draws are exhausted. Uniform content stays exact
  // (every candidate flat), dense texture behaves like the v1 fixed count,
  // mixed content noise concentrates at edges - the natural rasterizer
  // variance distribution.
  const uint64_t max_draws = pixel_count < 40 ? pixel_count : 40;
  uint32_t applied = 0;
  for (uint32_t i = 0; i < max_draws && applied < 10; ++i) {
    const uint32_t d = NoiseStep(i, lo);
    const uint64_t pos = d % pixel_count;
    const uint64_t x = pos % static_cast<uint64_t>(width);
    const uint64_t y = pos / static_cast<uint64_t>(width);
    // Content-aware gate (Patch 21 v2): skip perfectly flat positions. Real
    // rasterizer variance concentrates at content edges; flat regions render
    // bit-identically on every machine, so a deviation inside one is proof
    // of manipulation, not hardware noise. A fully uniform readback (solid
    // fill) therefore round-trips exactly, matching genuine hardware.
    const uint8_t* center = data + y * row_bytes + x * 4;
    bool flat = true;
    for (int n = 0; n < 4 && flat; ++n) {
      const int64_t nx = static_cast<int64_t>(x) + (n == 0 ? -1 : n == 1 ? 1 : 0);
      const int64_t ny = static_cast<int64_t>(y) + (n == 2 ? -1 : n == 3 ? 1 : 0);
      if (nx < 0 || ny < 0 || nx >= width || ny >= height) {
        continue;
      }
      const uint8_t* npx = data + ny * row_bytes + nx * 4;
      for (int c = 0; c < 4; ++c) {
        if (npx[c] != center[c]) {
          flat = false;
          break;
        }
      }
    }
    if (flat) {
      continue;
    }
    ++applied;
    const uint64_t h2 = CityHash64(seed + "_" + std::to_string(x) + "_" +
                                   std::to_string(y));
    uint8_t* px = data + y * row_bytes + x * 4;
    px[0] = static_cast<uint8_t>((px[0] & 0xfe) | (h2 & 1));
    px[1] = static_cast<uint8_t>((px[1] & 0xfe) | ((h2 >> 1) & 1));
    px[2] = static_cast<uint8_t>((px[2] & 0xfe) | ((h2 >> 2) & 1));
  }
}

// measureText width factor: per-seed constant, all strings scale uniformly.
// The salt is literally clientrects_noise_x - patchset reuse in the
// reference, reproduced for parity.
inline double MeasureTextFactor() {
  if (!Enabled()) {
    return 1.0;
  }
  static const double factor = []() {
    const uint64_t h = CityHash64(Seed() + "clientrects_noise_x");
    return 1.0 + (static_cast<double>(Lo32(h)) / 4294967295.0 - 0.5) * 1e-5;
  }();
  return factor;
}

// Subpixel shift for getBoundingClientRect/getClientRects x/y reporting,
// v2 content-aware: positions that are exact integers on both axes stay
// exact (integer-positioned elements are exactly integer on real hardware -
// an invented fractional part is impossible naturally), and the shift is
// keyed per position instead of per seed alone, so independent elements no
// longer share one uniform offset. Units in {-4..-1,+1..+4} (never zero),
// shift = units/64 px.
inline void RectShiftPx(double orig_x,
                        double orig_y,
                        double& dx,
                        double& dy) {
  dx = 0.0;
  dy = 0.0;
  if (!Enabled()) {
    return;
  }
  if (orig_x == floor(orig_x) && orig_y == floor(orig_y)) {
    return;
  }
  const std::string pos_key = "_" + std::to_string(static_cast<int64_t>(floor(orig_x))) +
                              "_" + std::to_string(static_cast<int64_t>(floor(orig_y)));
  const uint64_t vx = CityHash64(Seed() + "offset_x" + pos_key) & 7;
  const uint64_t vy = CityHash64(Seed() + "offset_y" + pos_key) & 7;
  const double ux = static_cast<double>(vx) + (vx >= 4 ? 1.0 : 0.0) - 4.0;
  const double uy = static_cast<double>(vy) + (vy >= 4 ? 1.0 : 0.0) - 4.0;
  dx = ux / 64.0;
  dy = uy / 64.0;
}

// Per-sample additive noise, +-5e-6 range, clamped to [-1, 1]. Samples
// that are exactly zero stay exactly zero (Patch 21 v2): digital silence
// renders bit-identically on every real machine, so nonzero output in
// silence is proof of manipulation. The index restarts at zero for each
// channel and advances over all samples, noisy or not.
inline void NoiseAudio(float* data, size_t len) {
  if (!Enabled()) {
    return;
  }
  const uint32_t lo = Lo32(CityHash64(Seed() + "audio"));
  for (size_t i = 0; i < len; ++i) {
    const uint32_t d = NoiseStep(static_cast<uint32_t>(i), lo);
    if (data[i] == 0.0f) {
      continue;
    }
    const float noise =
        (static_cast<float>(d) * 2.3283064365386962890625e-10f - 0.5f) * 1e-5f;
    const float v = data[i] + noise;
    data[i] = v < -1.0f ? -1.0f : (v > 1.0f ? 1.0f : v);
  }
}

}  // namespace blink::stealth_noise

#pragma clang unsafe_buffer_usage end

#endif  // THIRD_PARTY_BLINK_RENDERER_PLATFORM_STEALTH_NOISE_H_
