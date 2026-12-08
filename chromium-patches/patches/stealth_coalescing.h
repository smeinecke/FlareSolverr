// Generated into third_party/blink/renderer/platform/stealth_coalescing.h by
// apply.py. Coalesced-event fabrication for CDP-dispatched pointer input
// (issue #195, Layer 3), reproducing the reference binary's
// PointerEventFactory::Create patch.
//
// Stock CDP input always yields getCoalescedEvents().length == 1 - a hard
// automation signal, because real hardware at 125-1000Hz polling coalesces
// several moves per 60Hz frame. This header fabricates a deterministic
// interior batch per pointermove so the DOM-visible shape matches real
// high-rate OS input:
//
//   seed  = SuperFastHash(str(master_seed) + "coalesced") ^ int(x*1000)
//   count = 3 + lcg % 3              (3..5 entries incl. the real event)
//   pos_i = lerp(prev, cur, (i+1)/count) + per-axis jitter +-0.15px
//   t_i   = (ts - 16000us) + int(frac_i * 16000)   (prior-frame spread)
//
// The fabricated entries are inserted before the real event's own entry in
// the coalesced list; ordering is ascending and the final entry stays the
// real event, exactly like hardware coalescing.
//
// The exact LCG interleaving inside the reference binary is not fully
// recoverable from disassembly; this implementation fixes a deterministic
// two-stream scheme validated on the spec's measurable invariants (count
// distribution, lerp fractions, jitter bounds, timestamp spread,
// per-seed determinism). tests/unit/coalescing_reference.py is the
// bit-exact python oracle.

#ifndef THIRD_PARTY_BLINK_RENDERER_PLATFORM_STEALTH_COALESCING_H_
#define THIRD_PARTY_BLINK_RENDERER_PLATFORM_STEALTH_COALESCING_H_

#include <cstdint>
#include <string>

#include "base/command_line.h"
#include "base/no_destructor.h"
#include "base/time/time.h"
#include "third_party/blink/public/common/input/web_pointer_event.h"
#include "ui/gfx/geometry/point_f.h"
#include "third_party/blink/renderer/platform/wtf/vector.h"

namespace stealth_coalescing {

#pragma clang unsafe_buffer_usage begin

// Paul Hsieh's SuperFastHash, embedded like city64 in stealth_noise.h -
// modern chromium only carries rapidhash, but the reference binary's
// coalescing seed derives from SuperFastHash. Endianness-explicit
// little-endian byte assembly replaces the original aliasing casts.
inline uint32_t SuperFastHash(const char* data, size_t len) {
  if (len == 0) {
    return 0;
  }
  uint32_t hash = static_cast<uint32_t>(len);
  size_t blocks = len >> 2;
  const size_t rem = len & 3;
  for (; blocks > 0; --blocks) {
    const uint32_t lo = static_cast<uint32_t>(static_cast<uint8_t>(data[0])) |
                        (static_cast<uint32_t>(static_cast<uint8_t>(data[1]))
                         << 8);
    const uint32_t hi = static_cast<uint32_t>(static_cast<uint8_t>(data[2])) |
                        (static_cast<uint32_t>(static_cast<uint8_t>(data[3]))
                         << 8);
    hash += lo;
    const uint32_t tmp = (hi << 11) ^ hash;
    hash = (hash << 16) ^ tmp;
    data += 4;
    hash += hash >> 11;
  }
  if (rem == 3) {
    const uint32_t lo = static_cast<uint32_t>(static_cast<uint8_t>(data[0])) |
                        (static_cast<uint32_t>(static_cast<uint8_t>(data[1]))
                         << 8);
    hash += lo;
    hash ^= hash << 16;
    hash ^= static_cast<uint32_t>(static_cast<int8_t>(data[2])) << 18;
    hash += hash >> 11;
  } else if (rem == 2) {
    const uint32_t lo = static_cast<uint32_t>(static_cast<uint8_t>(data[0])) |
                        (static_cast<uint32_t>(static_cast<uint8_t>(data[1]))
                         << 8);
    hash += lo;
    hash ^= hash << 11;
    hash += hash >> 17;
  } else if (rem == 1) {
    hash += static_cast<uint32_t>(static_cast<int8_t>(data[0]));
    hash ^= hash << 10;
    hash += hash >> 1;
  }
  hash ^= hash << 3;
  hash += hash >> 5;
  hash ^= hash << 4;
  hash += hash >> 17;
  hash ^= hash << 25;
  hash += hash >> 6;
  return hash;
}

#pragma clang unsafe_buffer_usage end

// The raw --stealth-profile-seed switch value (decimal string), same source
// as stealth_noise.h - one master identity per browser launch.
inline const std::string& Seed() {
  static const base::NoDestructor<std::string> seed(
      base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(
          "stealth-profile-seed"));
  return *seed;
}

inline bool Enabled() {
  static const bool enabled =
      base::CommandLine::ForCurrentProcess()->HasSwitch(
          "stealth-input-coalescing") &&
      !Seed().empty();
  return enabled;
}

// Numerical Recipes LCG (stream A) and the reference's second interleaved
// stream (B). Stream A draws the batch count and per-entry x jitter, stream
// B the y jitter; B seeds from the first A output so the streams are
// deterministic and distinct.
inline uint32_t LcgA(uint32_t s) {
  return s * 1664525u + 1013904223u;
}

inline uint32_t LcgB(uint32_t s) {
  return s * 389851817u + 1196976434u;
}

// Per-axis jitter: uniform +-0.15px from the top 16 bits of the stream.
inline float Jitter(uint32_t state) {
  const double rand16 = static_cast<double>(state >> 16);
  return static_cast<float>((rand16 * (1.0 / 65536.0) - 0.5) * 0.3);
}

// Append the count-1 fabricated interior entries for one pointermove to
// |out|, oldest first. |web_pointer_event| is the real event (template),
// |prev_screen_position| the factory-tracked previous position (equal to
// the current position when no prior move exists - a degenerate zero
// movement vector, which is correct for a stationary pointer).
inline void Fabricate(const blink::WebPointerEvent& web_pointer_event,
                      const gfx::PointF& prev_screen_position,
                      blink::Vector<blink::WebPointerEvent>& out) {
  const gfx::PointF cur_screen = web_pointer_event.PositionInScreen();
  const gfx::PointF cur_widget = web_pointer_event.PositionInWidget();

  const std::string seed_input = Seed() + "coalesced";
  uint32_t a = SuperFastHash(seed_input.data(), seed_input.size()) ^
               static_cast<uint32_t>(
                   static_cast<int>(cur_screen.x() * 1000.0f));
  a = LcgA(a);
  uint32_t b = a;

  const uint32_t count = 3u + (a % 3u);
  const double dx = static_cast<double>(cur_screen.x()) -
                    static_cast<double>(prev_screen_position.x());
  const double dy = static_cast<double>(cur_screen.y()) -
                    static_cast<double>(prev_screen_position.y());
  // The screen/widget spaces differ by the constant window origin offset,
  // so one fabrication in screen space maps to widget space by translation.
  const double offset_x = static_cast<double>(cur_screen.x()) -
                          static_cast<double>(cur_widget.x());
  const double offset_y = static_cast<double>(cur_screen.y()) -
                          static_cast<double>(cur_widget.y());

  for (uint32_t i = 0; i + 1u < count; ++i) {
    const double frac = static_cast<double>(i + 1u) / static_cast<double>(count);
    a = LcgA(a);
    const float jx = Jitter(a);
    b = LcgB(b);
    const float jy = Jitter(b);

    blink::WebPointerEvent fab = web_pointer_event;
    const double fab_screen_x = static_cast<double>(cur_screen.x()) -
                                dx * (1.0 - frac) + static_cast<double>(jx);
    const double fab_screen_y = static_cast<double>(cur_screen.y()) -
                                dy * (1.0 - frac) + static_cast<double>(jy);
    fab.SetPositionInScreen(static_cast<float>(fab_screen_x),
                            static_cast<float>(fab_screen_y));
    fab.SetPositionInWidget(static_cast<float>(fab_screen_x - offset_x),
                            static_cast<float>(fab_screen_y - offset_y));
    const int64_t back_us = 16000 - static_cast<int64_t>(frac * 16000.0);
    fab.SetTimeStamp(web_pointer_event.TimeStamp() -
                     base::Microseconds(back_us));
    out.push_back(fab);
  }
}

}  // namespace stealth_coalescing

#endif  // THIRD_PARTY_BLINK_RENDERER_PLATFORM_STEALTH_COALESCING_H_
