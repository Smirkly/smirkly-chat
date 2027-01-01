#pragma once

#include <chrono>
#include <optional>
#include <string>

#include <userver/clients/http/client.hpp>
#include <userver/engine/deadline.hpp>
#include <userver/utils/statistics/metrics_storage_fwd.hpp>

#include <chat/platform/auth/access_token.hpp>

namespace smirkly::chat::platform::auth {

// Scoped to one WebSocket. Only the connection owner may check or renew it.
class ChatAccess final {
 public:
  enum class Status { kAllowed, kExpired, kDenied, kUnavailable };

  ChatAccess(AccessTokenClaims claims, std::string authorization,
             userver::utils::statistics::MetricsStoragePtr metrics);

  [[nodiscard]] Status Check(userver::clients::http::Client& client,
                             const std::string& url);
  [[nodiscard]] const AccessTokenClaims& Claims() const { return claims_; }

 private:
  using Clock = std::chrono::steady_clock;

  [[nodiscard]] bool Expired() const;

  userver::utils::statistics::MetricsStoragePtr metrics_;
  AccessTokenClaims claims_;
  std::string authorization_;
  userver::engine::Deadline token_deadline_;
  std::optional<Clock::time_point> confirmed_at_;
  Clock::time_point retry_after_{};
};

}  // namespace smirkly::chat::platform::auth
