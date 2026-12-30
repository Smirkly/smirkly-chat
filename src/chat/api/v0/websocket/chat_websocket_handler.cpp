#include <chat/api/v0/websocket/chat_websocket_handler.hpp>

#include <chrono>
#include <optional>
#include <string>
#include <utility>

#include <boost/uuid/random_generator.hpp>
#include <boost/uuid/uuid_io.hpp>
#include <userver/clients/http/component.hpp>
#include <userver/components/component_context.hpp>
#include <userver/components/statistics_storage.hpp>
#include <userver/engine/deadline.hpp>
#include <userver/engine/future_status.hpp>
#include <userver/engine/task/cancel.hpp>
#include <userver/engine/task/task_with_result.hpp>
#include <userver/formats/json/value_builder.hpp>
#include <userver/http/common_headers.hpp>
#include <userver/logging/log.hpp>
#include <userver/server/http/http_status.hpp>
#include <userver/utils/async.hpp>
#include <userver/utils/boost_uuid4.hpp>
#include <userver/yaml_config/merge_schemas.hpp>

#include <chat/api/v0/websocket/protocol/event_codec.hpp>
#include <chat/components/chat_application_component.hpp>
#include <chat/domain/types/user_id.hpp>
#include <chat/platform/auth/bearer_token.hpp>
#include <chat/platform/auth/chat_access.hpp>

namespace smirkly::chat::api::v0 {
namespace {

using platform::auth::ChatAccess;
using userver::websocket::CloseStatus;
constexpr auto kAccessRevoked = static_cast<CloseStatus>(4401);

std::string ConnectedMessage(const platform::auth::AccessTokenClaims& claims) {
  userver::formats::json::ValueBuilder payload;
  payload["user_id"] = claims.user_id;
  payload["session_id"] = claims.session_id;

  return websocket::protocol::EncodeServerEnvelope({
      .type = "system.connected",
      .request_id = std::nullopt,
      .payload = payload.ExtractValue(),
  });
}

struct ConnectionRegistration final {
  application::delivery::ConnectionRegistry& registry;
  std::string user_id;
  std::string connection_id;

  application::delivery::ConnectionRegistry::MailboxPtr mailbox{};

  void Suspend() {
    if (!mailbox) return;
    registry.Unregister(user_id, connection_id);
    mailbox.reset();
  }

  void Resume() {
    if (!mailbox) mailbox = registry.Register(user_id, connection_id);
  }

  ~ConnectionRegistration() { Suspend(); }
};

}  // namespace

ChatWebsocketHandler::ChatWebsocketHandler(
    const userver::components::ComponentConfig& config,
    const userver::components::ComponentContext& context)
    : WebsocketHandlerBase(config, context),
      http_client_(context.FindComponent<userver::components::HttpClient>()
                       .GetHttpClient()),
      metrics_(context.FindComponent<userver::components::StatisticsStorage>()
                   .GetMetricsStorage()),
      access_url_(config["access-url"].As<std::string>()),
      verifier_(context.FindComponent<platform::auth::JwksVerifierComponent>()),
      dispatcher_(context.FindComponent<components::ChatApplicationComponent>()
                      .GetSendMessageUseCase(),
                  context.FindComponent<components::ChatApplicationComponent>()
                      .GetConnectionRegistry()),
      connection_registry_(
          context.FindComponent<components::ChatApplicationComponent>()
              .GetConnectionRegistry()) {}

userver::yaml_config::Schema ChatWebsocketHandler::GetStaticConfigSchema() {
  return userver::yaml_config::MergeSchemas<WebsocketHandlerBase>(R"(
type: object
description: Authenticated Chat WebSocket
additionalProperties: false
properties:
    access-url:
        type: string
        description: Private Auth endpoint for checking Chat access
)");
}

bool ChatWebsocketHandler::HandleHandshake(
    userver::server::http::HttpRequest& request,
    userver::server::request::RequestContext& context) const {
  auto& response = request.GetHttpResponse();
  const auto token = platform::auth::ExtractBearerToken(
      request.GetHeader(userver::http::headers::kAuthorization));
  if (!token) {
    response.SetStatus(userver::server::http::HttpStatus::kUnauthorized);
    response.SetHeader(userver::http::headers::kWWWAuthenticate, "Bearer");
    return false;
  }

  try {
    ChatAccess access{verifier_.Verify(*token), "Bearer " + std::string(*token),
                      metrics_};
    const auto status = access.Check(http_client_, access_url_);
    if (status == ChatAccess::Status::kUnavailable) {
      response.SetStatus(
          userver::server::http::HttpStatus::kServiceUnavailable);
      return false;
    }
    if (status != ChatAccess::Status::kAllowed) {
      throw platform::auth::InvalidAccessToken("access denied");
    }
    context.SetUserData(std::move(access));
    return true;
  } catch (const platform::auth::JwksUnavailable& error) {
    LOG_WARNING() << "WebSocket authentication unavailable: " << error.what();
    response.SetStatus(userver::server::http::HttpStatus::kServiceUnavailable);
    return false;
  } catch (const platform::auth::InvalidAccessToken&) {
    response.SetStatus(userver::server::http::HttpStatus::kUnauthorized);
    response.SetHeader(userver::http::headers::kWWWAuthenticate,
                       "Bearer error=\"invalid_token\"");
    return false;
  }
}

void ChatWebsocketHandler::Handle(
    userver::websocket::WebSocketConnection& websocket,
    userver::server::request::RequestContext& context) const {
  auto& access = context.GetUserData<ChatAccess>();
  const auto& claims = access.Claims();
  userver::engine::TaskWithResult<userver::websocket::Message> reader;
  const auto connection_id =
      boost::uuids::to_string(boost::uuids::random_generator{}());
  ConnectionRegistration registration{connection_registry_, claims.user_id,
                                      connection_id};
  // Keep the transport alive during an outage, with no delivery mailbox
  // until Auth grants access again. Only terminal outcomes close the socket.
  const auto keep_open = [&] {
    if (userver::engine::current_task::ShouldCancel()) return false;
    const auto status = access.Check(http_client_, access_url_);
    if (status == ChatAccess::Status::kAllowed) {
      registration.Resume();
      return true;
    }
    registration.Suspend();
    if (status == ChatAccess::Status::kUnavailable) return true;

    if (reader.IsValid()) reader.SyncCancel();
    websocket.Close(status == ChatAccess::Status::kExpired
                        ? CloseStatus::kPolicyViolation
                        : kAccessRevoked);
    return false;
  };

  bool connected = false;
  const domain::UserId authenticated_user{
      userver::utils::BoostUuidFromString(claims.user_id)};

  while (keep_open()) {
    if (registration.mailbox && !connected) {
      websocket.SendText(ConnectedMessage(claims));
      connected = true;
    }
    if (!reader.IsValid()) {
      reader = userver::utils::Async("websocket-receive", [&websocket] {
        userver::websocket::Message incoming;
        websocket.Recv(incoming);
        return incoming;
      });
    }

    const auto poll_deadline =
        userver::engine::Deadline::FromDuration(std::chrono::milliseconds{100});
    const auto status = reader.WaitNothrowUntil(poll_deadline);
    if (status == userver::engine::FutureStatus::kCancelled) return;
    if (status == userver::engine::FutureStatus::kReady) {
      auto message = reader.Get();
      if (message.close_status) {
        websocket.Close(*message.close_status);
        return;
      }

      std::string response;
      std::optional<std::string> request_id;
      if (!message.is_text) {
        response = websocket::protocol::EncodeError(
            {.code = "chat.unsupported_frame",
             .message = "only text frames are supported"},
            std::nullopt);
      } else {
        try {
          const auto client_envelope =
              websocket::protocol::DecodeClientEnvelope(message.data);
          request_id = client_envelope.request_id;
          if (!keep_open()) return;
          if (registration.mailbox) {
            response = dispatcher_.Dispatch(client_envelope, authenticated_user,
                                            connection_id);
          }
        } catch (const websocket::protocol::InvalidEnvelope&) {
          response = websocket::protocol::EncodeError(
              {.code = "chat.invalid_event",
               .message = "invalid event envelope"},
              std::nullopt);
        }
      }
      if (!keep_open()) return;
      if (!registration.mailbox || response.empty()) {
        response = websocket::protocol::EncodeError(
            {.code = "chat.access_unavailable",
             .message = "access check unavailable"},
            request_id);
      }
      websocket.SendText(response);
    }

    std::string event;
    while (registration.mailbox && registration.mailbox->TryPop(event)) {
      if (!keep_open()) return;
      if (!registration.mailbox) break;
      websocket.SendText(event);
    }
  }
}

}  // namespace smirkly::chat::api::v0
