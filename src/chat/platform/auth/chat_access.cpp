#include <chat/platform/auth/chat_access.hpp>

#include <algorithm>
#include <exception>
#include <utility>

namespace smirkly::chat::platform::auth {
namespace {
using namespace std::chrono_literals;
constexpr auto kRecheckAfter = 20s;
constexpr auto kMaxAge = 30s;
constexpr auto kRequestTimeout = 2s;
}  // namespace

ChatAccess::ChatAccess(AccessTokenClaims claims, std::string authorization)
    : claims_(std::move(claims)),
      authorization_(std::move(authorization)),
      token_deadline_(
          userver::engine::Deadline::FromTimePoint(claims_.expires_at)) {}

bool ChatAccess::Expired() const {
  return token_deadline_.IsReached() ||
         std::chrono::system_clock::now() >= claims_.expires_at;
}

ChatAccess::Status ChatAccess::Check(userver::clients::http::Client& client,
                                     const std::string& url) {
  if (Expired()) return Status::kExpired;
  const auto started = Clock::now();
  if (confirmed_at_ && started < *confirmed_at_ + kRecheckAfter) {
    return Status::kAllowed;
  }

  // Count time spent waiting for Auth against both the previous grant
  // and the new one. A late response cannot reopen a stale connection.
  const auto deadline = std::min({started + kRequestTimeout,
                                  confirmed_at_.value_or(started) + kMaxAge,
                                  token_deadline_.GetTimePoint()});
  if (deadline <= started) return Status::kUnavailable;

  const auto timeout =
      std::chrono::ceil<std::chrono::milliseconds>(deadline - started);
  try {
    const auto response = client.CreateRequest()
                              .post(url)
                              .headers({{"Authorization", authorization_}})
                              .follow_redirects(false)
                              .retry(1)
                              .timeout(timeout)
                              .perform();
    if (Expired()) return Status::kExpired;
    if (Clock::now() >= deadline) return Status::kUnavailable;
    switch (response->status_code()) {
      case userver::http::StatusCode::kNoContent:
        confirmed_at_ = started;
        return Status::kAllowed;
      case userver::http::StatusCode::kUnauthorized:
        return Status::kDenied;
      default:
        return Status::kUnavailable;
    }
  } catch (const std::exception&) {
    return Expired() ? Status::kExpired : Status::kUnavailable;
  }
}

}  // namespace smirkly::chat::platform::auth
