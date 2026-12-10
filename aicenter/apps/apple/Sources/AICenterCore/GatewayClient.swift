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

public protocol GatewayServing: AnyObject {
    func login(username: String, password: String) async throws
    func logout() async
    func projects() async throws -> [ProjectSummary]
    func threads() async throws -> [ThreadSummary]
    func archivedThreads() async throws -> [ThreadSummary]
    func thread(_ id: String) async throws -> ThreadDetail
    func history(_ id: String, cursor: String?) async throws -> HistoryResponse
    func send(text: String, threadID: String?, projectID: String?, profile: String) async throws -> CommandRecord
    func send(text: String, threadID: String?, projectID: String?, profile: String, planMode: Bool,
              taskMode: String?, attachments: [ChatAttachment]) async throws -> CommandRecord
    func setPlanMode(_ id: String, enabled: Bool) async throws
    func goal(_ id: String) async throws -> ThreadGoal?
    func setGoal(_ id: String, objective: String) async throws -> ThreadGoal
    func clearGoal(_ id: String) async throws
    func recordSkill(_ id: String, name: String, description: String, instructions: String) async throws -> String
    func renameProject(_ id: String, title: String) async throws
    func archiveProjectChats(_ id: String) async throws
    func removeProject(_ id: String) async throws
    func renameThread(_ id: String, title: String) async throws
    func moveThread(_ id: String, projectID: String?) async throws
    func archiveThread(_ id: String, archived: Bool) async throws
    func deleteThread(_ id: String) async throws
    func branchThread(_ id: String) async throws -> ThreadSummary
    func preview(threadID: String, itemID: String) async throws -> PreviewTarget
    func modelConfig() async throws -> ModelConfigResponse
    func saveProvider(id: String?, displayName: String, baseURL: String, model: String, secret: String?) async throws -> ModelProviderPublic
    func saveTiers(_ tiers: [String: [String: String?]]) async throws
    func connect(threadID: String, after: Int, epoch: Int, onEvent: @escaping @Sendable (NativeEvent) -> Void)
    func disconnect()
}

public extension GatewayServing {
    func logout() async {}

    func send(text: String, threadID: String?, projectID: String?, profile: String, planMode: Bool,
              taskMode: String?, attachments: [ChatAttachment]) async throws -> CommandRecord {
        guard !planMode, taskMode == nil, attachments.isEmpty else {
            throw GatewayError.server(501, "Composer extensions are unavailable.")
        }
        return try await send(text: text, threadID: threadID, projectID: projectID, profile: profile)
    }
    func archivedThreads() async throws -> [ThreadSummary] { [] }
    func setPlanMode(_ id: String, enabled: Bool) async throws { throw GatewayError.server(501, "Plan mode is unavailable.") }
    func goal(_ id: String) async throws -> ThreadGoal? { nil }
    func setGoal(_ id: String, objective: String) async throws -> ThreadGoal { throw GatewayError.server(501, "Goals are unavailable.") }
    func clearGoal(_ id: String) async throws { throw GatewayError.server(501, "Goals are unavailable.") }
    func recordSkill(_ id: String, name: String, description: String, instructions: String) async throws -> String { throw GatewayError.server(501, "Skill recording is unavailable.") }
    func renameProject(_ id: String, title: String) async throws { throw GatewayError.server(501, "Project editing is unavailable.") }
    func archiveProjectChats(_ id: String) async throws { throw GatewayError.server(501, "Project chat archiving is unavailable.") }
    func removeProject(_ id: String) async throws { throw GatewayError.server(501, "Project removal is unavailable.") }
    func renameThread(_ id: String, title: String) async throws { throw GatewayError.server(501, "Chat renaming is unavailable.") }
    func moveThread(_ id: String, projectID: String?) async throws { throw GatewayError.server(501, "Moving chats is unavailable.") }
    func archiveThread(_ id: String, archived: Bool) async throws { throw GatewayError.server(501, "Chat archiving is unavailable.") }
    func deleteThread(_ id: String) async throws { throw GatewayError.server(501, "Chat deletion is unavailable.") }
    func branchThread(_ id: String) async throws -> ThreadSummary { throw GatewayError.server(501, "Branching chats is unavailable.") }
    func preview(threadID: String, itemID: String) async throws -> PreviewTarget { throw GatewayError.server(501, "Preview is unavailable.") }
    func modelConfig() async throws -> ModelConfigResponse { throw GatewayError.server(501, "Model settings are unavailable.") }
    func saveProvider(id: String?, displayName: String, baseURL: String, model: String, secret: String?) async throws -> ModelProviderPublic { throw GatewayError.server(501, "Model settings are unavailable.") }
    func saveTiers(_ tiers: [String: [String: String?]]) async throws { throw GatewayError.server(501, "Model settings are unavailable.") }
}

public final class GatewayClient: GatewayServing {
    public static var defaultBaseURL: URL {
        URL(string: ProcessInfo.processInfo.environment["AICENTER_GATEWAY_URL"] ?? "http://127.0.0.1:18787")!
    }

    public let baseURL: URL
    public private(set) var sessionToken: String?
    private let session: URLSession
    private let decoder: JSONDecoder
    private let encoder: JSONEncoder
    private var socket: URLSessionWebSocketTask?

    public init(baseURL: URL = GatewayClient.defaultBaseURL, sessionToken: String? = ProcessInfo.processInfo.environment["AICENTER_SESSION"], session: URLSession = .shared) {
        self.baseURL = baseURL
        self.sessionToken = sessionToken ?? SessionKeychain.load()
        self.session = session
        self.decoder = JSONDecoder()
        self.encoder = JSONEncoder()
    }

    public func login(username: String, password: String) async throws {
        struct LoginResponse: Decodable { let token: String }
        let body = try JSONSerialization.data(withJSONObject: ["username": username, "password": password])
        let response = try await request(path: "/api/v1/auth/login", method: "POST", body: body, as: LoginResponse.self)
        sessionToken = response.token
        SessionKeychain.save(response.token)
    }

    public func logout() async {
        var request = URLRequest(url: baseURL.appendingPathComponent("api/v1/auth/logout"))
        request.httpMethod = "POST"
        if let sessionToken { request.setValue("Bearer \(sessionToken)", forHTTPHeaderField: "Authorization") }
        _ = try? await session.data(for: request)
        sessionToken = nil
        SessionKeychain.clear()
        disconnect()
    }

    public func projects() async throws -> [ProjectSummary] {
        try await request(path: "/api/v1/projects", method: "GET", body: nil, as: APIEnvelope<[ProjectSummary]>.self).data
    }

    public func threads() async throws -> [ThreadSummary] {
        try await request(path: "/api/v1/threads", method: "GET", body: nil, as: APIEnvelope<[ThreadSummary]>.self).data
    }

    public func archivedThreads() async throws -> [ThreadSummary] {
        try await request(path: "/api/v1/threads?includeArchived=1", method: "GET", body: nil, as: APIEnvelope<[ThreadSummary]>.self).data.filter { $0.archived == true }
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
        try await send(text: text, threadID: threadID, projectID: projectID, profile: profile, planMode: false, taskMode: nil, attachments: [])
    }

    public func send(text: String, threadID: String? = nil, projectID: String? = nil, profile: String,
                     planMode: Bool, taskMode: String? = nil, attachments: [ChatAttachment] = []) async throws -> CommandRecord {
        var payload: [String: Any] = ["id": UUID().uuidString.lowercased(), "text": text, "profile": profile,
                                      "source": "desktop", "mode": "start", "plan_mode": planMode]
        if let threadID { payload["thread_id"] = threadID }
        if let projectID { payload["project_id"] = projectID }
        if let taskMode { payload["task_mode"] = taskMode }
        let images = attachments.filter(\.isImage).map {
            ["name": $0.name, "mime_type": $0.mimeType, "data": $0.data.base64EncodedString()]
        }
        let files = attachments.filter { !$0.isImage }.map {
            ["name": $0.name, "relative_path": $0.relativePath, "mime_type": $0.mimeType,
             "data": $0.data.base64EncodedString()]
        }
        if !images.isEmpty { payload["images"] = images }
        if !files.isEmpty { payload["files"] = files }
        let data = try JSONSerialization.data(withJSONObject: payload)
        return try await request(path: "/api/v1/commands", method: "POST", body: data, as: CommandRecord.self)
    }

    public func setPlanMode(_ id: String, enabled: Bool) async throws {
        _ = try await request(path: "/api/v1/threads/\(pathID(id))", method: "PATCH", body: jsonData(["plan_mode": enabled]), as: EmptyResponse.self)
    }

    public func goal(_ id: String) async throws -> ThreadGoal? {
        let result = try await request(path: "/api/v1/threads/\(pathID(id))/goal", method: "GET", body: nil, as: GoalEnvelope.self)
        return result.goal
    }

    public func setGoal(_ id: String, objective: String) async throws -> ThreadGoal {
        let result = try await request(path: "/api/v1/threads/\(pathID(id))/goal", method: "POST", body: jsonData(["objective": objective]), as: GoalEnvelope.self)
        guard let goal = result.goal else { throw GatewayError.invalidResponse }
        return goal
    }

    public func clearGoal(_ id: String) async throws {
        _ = try await request(path: "/api/v1/threads/\(pathID(id))/goal", method: "DELETE", body: nil, as: EmptyResponse.self)
    }

    public func recordSkill(_ id: String, name: String, description: String, instructions: String) async throws -> String {
        let result = try await request(path: "/api/v1/threads/\(pathID(id))/skills", method: "POST",
                                       body: jsonData(["name": name, "description": description, "instructions": instructions]),
                                       as: RecordedSkillResponse.self)
        return result.path
    }

    public func renameProject(_ id: String, title: String) async throws {
        _ = try await request(path: "/api/v1/projects/\(pathID(id))", method: "PATCH", body: jsonData(["title": title]), as: EmptyResponse.self)
    }

    public func archiveProjectChats(_ id: String) async throws {
        _ = try await request(path: "/api/v1/projects/\(pathID(id))/archive-chats", method: "POST", body: jsonData([:]), as: EmptyResponse.self)
    }

    public func removeProject(_ id: String) async throws {
        _ = try await request(path: "/api/v1/projects/\(pathID(id))", method: "DELETE", body: nil, as: EmptyResponse.self)
    }

    public func renameThread(_ id: String, title: String) async throws {
        _ = try await request(path: "/api/v1/threads/\(pathID(id))", method: "PATCH", body: jsonData(["title": title]), as: EmptyResponse.self)
    }

    public func moveThread(_ id: String, projectID: String?) async throws {
        let projectValue: Any = projectID.map { $0 as Any } ?? NSNull()
        _ = try await request(path: "/api/v1/threads/\(pathID(id))", method: "PATCH", body: jsonData(["project_id": projectValue]), as: EmptyResponse.self)
    }

    public func archiveThread(_ id: String, archived: Bool) async throws {
        let action = archived ? "archive" : "unarchive"
        _ = try await request(path: "/api/v1/threads/\(pathID(id))/\(action)", method: "POST", body: jsonData([:]), as: EmptyResponse.self)
    }

    public func deleteThread(_ id: String) async throws {
        _ = try await request(path: "/api/v1/threads/\(pathID(id))", method: "DELETE", body: nil, as: EmptyResponse.self)
    }

    public func branchThread(_ id: String) async throws -> ThreadSummary {
        let result = try await request(path: "/api/v1/threads/\(pathID(id))/children", method: "POST", body: jsonData([:]), as: BranchThreadResponse.self)
        return result.thread
    }

    public func modelConfig() async throws -> ModelConfigResponse {
        try await request(path: "/api/v1/model-config", method: "GET", body: nil, as: ModelConfigResponse.self)
    }

    public func saveProvider(id: String?, displayName: String, baseURL: String, model: String, secret: String?) async throws -> ModelProviderPublic {
        var body: [String: Any] = ["display_name": displayName, "base_url": baseURL, "model": model]
        if let secret, !secret.isEmpty { body["secret"] = secret }
        let path = id.map { "/api/v1/model-providers/\(pathID($0))" } ?? "/api/v1/model-providers"
        return try await request(path: path, method: "POST", body: jsonData(body), as: ModelProviderPublic.self)
    }

    public func saveTiers(_ tiers: [String: [String: String?]]) async throws {
        var encoded: [String: [String: Any]] = [:]
        for (tier, choice) in tiers {
            var item: [String: Any] = [:]
            if let primary = choice["primary"] ?? nil { item["primary_provider_id"] = primary }
            if let fallback = choice["fallback"] ?? nil, !fallback.isEmpty { item["fallback_provider_id"] = fallback }
            encoded[tier] = item
        }
        _ = try await request(path: "/api/v1/model-tiers", method: "POST", body: jsonData(["tiers": encoded]), as: EmptyResponse.self)
    }

    public func preview(threadID: String, itemID: String) async throws -> PreviewTarget {
        var components = URLComponents()
        components.path = "/api/v1/threads/\(pathID(threadID))/preview"
        components.queryItems = [URLQueryItem(name: "itemId", value: itemID)]
        let result = try await request(path: components.string!, method: "GET", body: nil, as: PreviewResponse.self)
        guard let url = URL(string: result.url, relativeTo: baseURL)?.absoluteURL else { throw GatewayError.invalidResponse }
        return PreviewTarget(url: url, kind: result.kind)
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

    private func jsonData(_ value: [String: Any]) -> Data? {
        try? JSONSerialization.data(withJSONObject: value)
    }

    private func pathID(_ value: String) -> String {
        value.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? value
    }
}

private struct EmptyResponse: Decodable {}
private struct GoalEnvelope: Decodable { let goal: ThreadGoal? }
private struct RecordedSkillResponse: Decodable { let name: String; let path: String }
