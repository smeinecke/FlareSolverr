// Generated into third_party/blink/renderer/platform/stealth_coalescing.h by
// apply.py. Stateful coalesced-event virtualization for CDP-dispatched pointer
// input (issue #280), gated on --stealth-input-coalescing.
//
// Stock CDP input yields getCoalescedEvents().length == 1 on every move and a
// singleton predicted-event list. Real hardware at 125-1000Hz polling feeds
// several moves per rendered frame; the frame-aligned input queue then exposes
// those samples through getCoalescedEvents(), while InputEventPrediction uses
// the same samples to synthesize getPredictedEvents(). This header maintains a
// virtual hardware stream per PointerEventFactory:
//
//   rate    = --stealth-mouse-poll-rate (125/250/500/1000Hz, default 125)
//   count   = grid-sample crossings since the previous dispatch
//   t_i     = document_origin + grid_phase + n * poll_period
//   pos_i   = round(lerp(prev, cur, i / count) + sub-integer jitter)
//
// A long delivery gap is a pointer restart, not evidence that dozens of frame
// dispatches were lost: the next event is usually a singleton again. The last
// coalesced entry remains the real dispatched event, and the virtual parent
// timestamp is moved onto the document-relative polling grid so parent and
// batch timestamps stay coherent and integer in the DOM. The virtual samples
// also drive a real ui::KalmanPredictor, which
// produces fractional predicted positions with unchanged screen coordinates -
// the same shape hardware input produces upstream of PointerEventFactory.
//
// This is deliberately opt-in. Fabricating coalesced events injects new trusted
// PointerEvents into pages, so a construction bug is more disruptive than
// readback noise. tests/unit/coalescing_reference.py is the Python oracle for
// the deterministic portions of the model.

#ifndef THIRD_PARTY_BLINK_RENDERER_PLATFORM_STEALTH_COALESCING_H_
#define THIRD_PARTY_BLINK_RENDERER_PLATFORM_STEALTH_COALESCING_H_

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <memory>
#include <string>

#include "base/command_line.h"
#include "base/no_destructor.h"
#include "base/time/time.h"
#include "third_party/blink/public/common/input/web_pointer_event.h"
#include "third_party/blink/renderer/platform/wtf/vector.h"
#include "ui/base/prediction/kalman_predictor.h"
#include "ui/gfx/geometry/point_f.h"

namespace stealth_coalescing {

#pragma clang unsafe_buffer_usage begin

// Paul Hsieh's SuperFastHash, embedded like city64 in stealth_noise.h. The
// stateful LCG below uses it only to seed the virtual input stream; phase and
// positions remain deterministic for a fixed seed and input sequence, but are
// not byte-identical across different wall-clock dispatch timing.
inline uint32_t SuperFastHash(const char* data, size_t len) {
  if (len == 0) {
    return 0;
  }
  uint32_t hash = static_cast<uint32_t>(len);
  size_t blocks = len >> 2;
  const size_t rem = len & 3;
  for (; blocks > 0; --blocks) {
    const uint32_t lo =
        static_cast<uint32_t>(static_cast<uint8_t>(data[0])) |
        (static_cast<uint32_t>(static_cast<uint8_t>(data[1])) << 8);
    const uint32_t hi =
        static_cast<uint32_t>(static_cast<uint8_t>(data[2])) |
        (static_cast<uint32_t>(static_cast<uint8_t>(data[3])) << 8);
    hash += lo;
    const uint32_t tmp = (hi << 11) ^ hash;
    hash = (hash << 16) ^ tmp;
    data += 4;
    hash += hash >> 11;
  }
  if (rem == 3) {
    const uint32_t lo =
        static_cast<uint32_t>(static_cast<uint8_t>(data[0])) |
        (static_cast<uint32_t>(static_cast<uint8_t>(data[1])) << 8);
    hash += lo;
    hash ^= hash << 16;
    hash ^= static_cast<uint32_t>(static_cast<int8_t>(data[2])) << 18;
    hash += hash >> 11;
  } else if (rem == 2) {
    const uint32_t lo =
        static_cast<uint32_t>(static_cast<uint8_t>(data[0])) |
        (static_cast<uint32_t>(static_cast<uint8_t>(data[1])) << 8);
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
  static const bool enabled = base::CommandLine::ForCurrentProcess()->HasSwitch(
                                  "stealth-input-coalescing") &&
                              !Seed().empty();
  return enabled;
}

// The profile-selected USB polling rate. Invalid or absent values fall back to
// the dominant commodity-mouse rate.
inline int PollRateHz() {
  static const int rate = [] {
    const std::string raw =
        base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(
            "stealth-mouse-poll-rate");
    if (raw == "250" || raw == "500" || raw == "1000") {
      return std::stoi(raw);
    }
    return 125;
  }();
  return rate;
}

inline int64_t PollPeriodUs() {
  return 1000000 / PollRateHz();
}

// Numerical Recipes LCG. One stream is enough now that count and timestamps are
// derived from the measured dispatch cadence; the stream only drives phase and
// sub-integer position jitter.
inline uint32_t Lcg(uint32_t state) {
  return state * 1664525u + 1013904223u;
}

// A ~35ms cutoff preserves the occasional 32ms dropped-frame batch while
// treating the common 40ms+ post-idle move as a new one-sample hardware burst.
constexpr int64_t kMaxContinuousGapUs = 35000;
constexpr double kResumeDoubleSampleProbability = 0.08;

struct State {
  State() : rng_(InitialRng()), grid_offset_us_(0), has_last_sample_(false) {
    Reset();
  }

  void Reset() {
    has_last_sample_ = false;
    last_sample_time_ = base::TimeTicks();
    last_sample_screen_ = gfx::PointF();
    grid_offset_us_ = 0;
    predictor_.Reset();
  }

  double NextUnit() {
    rng_ = Lcg(rng_);
    return static_cast<double>(rng_ >> 8) * (1.0 / 16777216.0);
  }

  double NextJitter() { return (NextUnit() - 0.5) * 0.5; }

  static uint32_t InitialRng() {
    const std::string input = Seed() + "coalesced-v2";
    return SuperFastHash(input.data(), input.size());
  }

  uint32_t rng_;
  int64_t grid_offset_us_;
  bool has_last_sample_;
  base::TimeTicks last_sample_time_;
  gfx::PointF last_sample_screen_;
  ui::KalmanPredictor predictor_;
};

// Non-move pointer events terminate the hardware motion stream the same way
// InputEventPrediction resets its mouse predictor upstream.
inline void ObserveEvent(const blink::WebPointerEvent& web_pointer_event,
                         State& state) {
  if (web_pointer_event.GetType() != blink::WebInputEvent::Type::kPointerMove ||
      web_pointer_event.pointer_type !=
          blink::WebPointerProperties::PointerType::kMouse) {
    state.Reset();
  }
}

inline void ObserveRealBatch(
    const blink::Vector<blink::WebPointerEvent>& coalesced_events,
    const base::TimeTicks& grid_epoch,
    State& state) {
  if (coalesced_events.empty()) {
    return;
  }
  for (const auto& event : coalesced_events) {
    state.predictor_.Update(ui::InputPredictor::InputData(
        event.PositionInWidget(), event.TimeStamp()));
  }
  state.last_sample_time_ = coalesced_events.back().TimeStamp();
  state.last_sample_screen_ = coalesced_events.back().PositionInScreen();
  state.grid_offset_us_ =
      (state.last_sample_time_ - grid_epoch).InMicroseconds() % PollPeriodUs();
  if (state.grid_offset_us_ < 0) {
    state.grid_offset_us_ += PollPeriodUs();
  }
  state.has_last_sample_ = true;
}

inline base::TimeDelta RoundToMillisecond(base::TimeDelta timestamp) {
  const int64_t rounded_us =
      static_cast<int64_t>(std::llround(timestamp.InMicrosecondsF() / 1000.0)) *
      1000;
  return base::Microseconds(rounded_us);
}

// Convert a singleton CDP mousemove into the virtual hardware sample batch that
// should have produced it. Returns false when the incoming batch is already
// multi-entry (left untouched) or when the event is outside the mousemove
// scope.
inline bool Virtualize(
    const blink::WebPointerEvent& web_pointer_event,
    const gfx::PointF& previous_screen_position,
    const blink::Vector<blink::WebPointerEvent>& coalesced_events,
    const base::TimeTicks& grid_epoch,
    State& state,
    blink::Vector<blink::WebPointerEvent>& virtual_coalesced,
    blink::Vector<blink::WebPointerEvent>& virtual_predicted,
    base::TimeTicks& effective_event_time) {
  virtual_coalesced.clear();
  virtual_predicted.clear();
  effective_event_time = web_pointer_event.TimeStamp();

  if (!Enabled() ||
      web_pointer_event.GetType() != blink::WebInputEvent::Type::kPointerMove ||
      web_pointer_event.pointer_type !=
          blink::WebPointerProperties::PointerType::kMouse ||
      web_pointer_event.TimeStamp().is_null()) {
    return false;
  }
  if (coalesced_events.empty()) {
    return false;
  }
  if (coalesced_events.size() != 1) {
    ObserveRealBatch(coalesced_events, grid_epoch, state);
    return false;
  }

  const int64_t period_us = PollPeriodUs();
  const base::TimeTicks raw_time = web_pointer_event.TimeStamp();
  const gfx::PointF current_screen = web_pointer_event.PositionInScreen();
  const gfx::PointF current_widget = web_pointer_event.PositionInWidget();
  const double offset_x = static_cast<double>(current_screen.x()) -
                          static_cast<double>(current_widget.x());
  const double offset_y = static_cast<double>(current_screen.y()) -
                          static_cast<double>(current_widget.y());

  bool continuous = false;
  uint32_t count = 1;
  base::TimeTicks current_time = raw_time;
  gfx::PointF start_screen = previous_screen_position;

  if (state.has_last_sample_) {
    const base::TimeDelta raw_gap = raw_time - state.last_sample_time_;
    const double gap_us = std::max(0.0, raw_gap.InMicrosecondsF());
    if (gap_us <= kMaxContinuousGapUs) {
      continuous = true;
      const int64_t raw_us = (raw_time - grid_epoch).InMicroseconds();
      const int64_t last_us =
          (state.last_sample_time_ - grid_epoch).InMicroseconds();
      const int64_t raw_index = static_cast<int64_t>(std::floor(
          static_cast<double>(raw_us - state.grid_offset_us_) / period_us));
      const int64_t last_index = static_cast<int64_t>(std::floor(
          static_cast<double>(last_us - state.grid_offset_us_) / period_us));
      const int64_t grid_samples = raw_index - last_index;
      if (grid_samples >= 1) {
        count = static_cast<uint32_t>(grid_samples);
        current_time = grid_epoch + base::Microseconds(state.grid_offset_us_ +
                                                       raw_index * period_us);
      } else {
        // Two renderer dispatches can arrive between USB poll ticks. Keep the
        // second DOM event on the previous poll timestamp instead of moving
        // the parent event into the future.
        count = 1;
        current_time = state.last_sample_time_;
      }
      start_screen = state.last_sample_screen_;
    }
  }

  if (!continuous) {
    count = state.NextUnit() < kResumeDoubleSampleProbability ? 2u : 1u;
    (void)state.NextUnit();
    current_time = grid_epoch + RoundToMillisecond(raw_time - grid_epoch);
    if (state.has_last_sample_ && current_time <= state.last_sample_time_) {
      current_time = state.last_sample_time_ + base::Microseconds(period_us);
    }
    state.grid_offset_us_ =
        (current_time - grid_epoch).InMicroseconds() % period_us;
    if (state.grid_offset_us_ < 0) {
      state.grid_offset_us_ += period_us;
    }
  }

  const double dx = static_cast<double>(current_screen.x()) -
                    static_cast<double>(start_screen.x());
  const double dy = static_cast<double>(current_screen.y()) -
                    static_cast<double>(start_screen.y());

  for (uint32_t i = 1; i <= count; ++i) {
    blink::WebPointerEvent sample = web_pointer_event;
    const base::TimeTicks sample_time =
        current_time -
        base::Microseconds(static_cast<int64_t>(count - i) * period_us);
    sample.SetTimeStamp(sample_time);

    if (i != count) {
      const double fraction =
          static_cast<double>(i) / static_cast<double>(count);
      const double screen_x =
          std::nearbyint(static_cast<double>(start_screen.x()) + dx * fraction +
                         state.NextJitter());
      const double screen_y =
          std::nearbyint(static_cast<double>(start_screen.y()) + dy * fraction +
                         state.NextJitter());
      sample.SetPositionInScreen(static_cast<float>(screen_x),
                                 static_cast<float>(screen_y));
      sample.SetPositionInWidget(static_cast<float>(screen_x - offset_x),
                                 static_cast<float>(screen_y - offset_y));
    }

    virtual_coalesced.push_back(sample);
    state.predictor_.Update(ui::InputPredictor::InputData(
        sample.PositionInWidget(), sample.TimeStamp()));
  }

  state.has_last_sample_ = true;
  state.last_sample_time_ = current_time;
  state.last_sample_screen_ = current_screen;
  effective_event_time = current_time;

  // Mirror InputEventPrediction::AddPredictedEvents for the virtual sample
  // stream: the real Kalman predictor chooses both the interval and whether a
  // prediction is stable enough to emit.
  base::TimeTicks predict_time = state.last_sample_time_;
  const base::TimeTicks max_prediction_time =
      state.last_sample_time_ + state.predictor_.MaxPredictionTime();
  while (true) {
    predict_time += state.predictor_.TimeInterval();
    if (predict_time > max_prediction_time) {
      break;
    }
    std::unique_ptr<ui::InputPredictor::InputData> prediction =
        state.predictor_.GeneratePrediction(predict_time, base::Seconds(0));
    if (!prediction) {
      break;
    }
    blink::WebPointerEvent predicted = web_pointer_event;
    predicted.SetTimeStamp(predict_time);
    predicted.SetPositionInWidget(prediction->pos);
    virtual_predicted.push_back(predicted);
  }
  return true;
}

}  // namespace stealth_coalescing

#endif  // THIRD_PARTY_BLINK_RENDERER_PLATFORM_STEALTH_COALESCING_H_
