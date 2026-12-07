import Foundation

public enum GatewayError: Error, LocalizedError {
    case invalidResponse
    case server(Int, String)
    case offline

    public var errorDescription: String? {
        switch self {
        case .invalidResponse: return "Gateway returned an invalid response."
        case let .server(code, message): return "Gateway error \(code): \(message)"
        case .offline: return "Gateway is offline."
        }
    }
}

public final class GatewayClient {
    public let baseURL: URL
    public let sessionToken: String?
    private let session: URLSession
    private let decoder: JSONDecoder
    private let encoder: JSONEncoder
    private var socket: URLSessionWebSocketTask?

    public init(baseURL: URL = URL(string: ProcessInfo.processInfo.environment["AICENTER_GATEWAY_URL"] ?? "http://127.0.0.1:8787")!, sessionToken: String? = ProcessInfo.processInfo.environment["AICENTER_SESSION"], session: URLSession = .shared) {
        self.baseURL = baseURL
        self.sessionToken = sessionToken
        self.session = session
        self.decoder = JSONDecoder()
        self.encoder = JSONEncoder()
    }

    public func projects() async throws -> [ProjectSummary] {
        try await request(path: "/api/v1/projects", method: "GET", body: nil, as: APIEnvelope<[ProjectSummary]>.self).data
    }

    public func threads() async throws -> [ThreadSummary] {
        try await request(path: "/api/v1/threads", method: "GET", body: nil, as: APIEnvelope<[ThreadSummary]>.self).data
    }

    public func thread(_ id: String) async throws -> ThreadDetail {
        try await request(path: "/api/v1/threads/\(id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed)!)?includeEvents=0", method: "GET", body: nil, as: ThreadDetail.self)
    }

    public func history(_ id: String, cursor: String? = nil) async throws -> HistoryResponse {
        var path = "/api/v1/threads/\(id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed)!)/history?kind=items&limit=100"
        if let cursor { path += "&cursor=\(cursor.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed)!)" }
        return try await request(path: path, method: "GET", body: nil, as: HistoryResponse.self)
    }

    public func send(text: String, threadID: String? = nil, projectID: String? = nil, profile: String) async throws -> CommandRecord {
        var payload: [String: Any] = ["id": UUID().uuidString.lowercased(), "text": text, "profile": profile, "source": "desktop", "mode": "start"]
        if let threadID { payload["thread_id"] = threadID }
        if let projectID { payload["project_id"] = projectID }
        let data = try JSONSerialization.data(withJSONObject: payload)
        return try await request(path: "/api/v1/commands", method: "POST", body: data, as: CommandRecord.self)
    }

    public func connect(threadID: String, after: Int, epoch: Int, onEvent: @escaping @Sendable (NativeEvent) -> Void) {
        socket?.cancel(with: .goingAway, reason: nil)
        var request = URLRequest(url: baseURL.appendingPathComponent("api/v1/events/ws"))
        if let sessionToken { request.setValue("Bearer \(sessionToken)", forHTTPHeaderField: "Authorization") }
        let task = session.webSocketTask(with: request)
        socket = task
        task.resume()
        let message = ["type": "subscribe", "threadId": threadID, "after": after, "streamEpoch": epoch] as [String: Any]
        if let data = try? JSONSerialization.data(withJSONObject: message), let string = String(data: data, encoding: .utf8) {
            task.send(.string(string)) { _ in }
        }
        receive(onEvent: onEvent)
    }

    public func disconnect() {
        socket?.cancel(with: .goingAway, reason: nil)
        socket = nil
    }

    private func receive(onEvent: @escaping @Sendable (NativeEvent) -> Void) {
        socket?.receive { [weak self] result in
            guard let self else { return }
            if case let .success(message) = result {
                let data: Data?
                switch message {
                case let .data(value): data = value
                case let .string(value): data = value.data(using: .utf8)
                @unknown default: data = nil
                }
                if let data, let event = try? self.decoder.decode(NativeEvent.self, from: data) { onEvent(event) }
                self.receive(onEvent: onEvent)
            }
        }
    }

    private func request<T: Decodable>(path: String, method: String, body: Data?, as type: T.Type) async throws -> T {
        var request = URLRequest(url: URL(string: path, relativeTo: baseURL)!)
        request.httpMethod = method
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if let sessionToken { request.setValue("Bearer \(sessionToken)", forHTTPHeaderField: "Authorization") }
        request.httpBody = body
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw GatewayError.invalidResponse }
        guard (200..<300).contains(http.statusCode) else {
            let message = String(data: data, encoding: .utf8) ?? "request failed"
            throw GatewayError.server(http.statusCode, message)
        }
        return try decoder.decode(T.self, from: data)
    }
}
