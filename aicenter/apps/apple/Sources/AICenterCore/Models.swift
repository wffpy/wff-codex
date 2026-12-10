import Foundation

public struct ProjectSummary: Codable, Identifiable, Hashable {
    public let id: String
    public let title: String
    public let workspace: String?
    public init(id: String, title: String, workspace: String? = nil) { self.id = id; self.title = title; self.workspace = workspace }
}

public struct ThreadSummary: Codable, Identifiable, Hashable {
    public let id: String
    public let title: String
    public let workspace: String
    public let profile: String
    public let status: String
    public let archived: Bool
    public let planMode: Bool
    public let projectID: String?
    public let automationID: String?
    public let automationRunID: String?
    public init(id: String, title: String, workspace: String, profile: String, status: String, archived: Bool = false, planMode: Bool = false,
                projectID: String? = nil, automationID: String? = nil, automationRunID: String? = nil) {
        self.id=id; self.title=title; self.workspace=workspace; self.profile=profile; self.status=status
        self.archived=archived
        self.planMode=planMode
        self.projectID=projectID; self.automationID=automationID; self.automationRunID=automationRunID
    }

    enum CodingKeys: String, CodingKey {
        case id, title, workspace, profile, status, archived, planMode = "plan_mode"
        case projectID = "project_id"
        case automationID = "automation_id"
        case automationRunID = "automation_run_id"
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        title = try container.decode(String.self, forKey: .title)
        workspace = try container.decode(String.self, forKey: .workspace)
        profile = try container.decode(String.self, forKey: .profile)
        status = try container.decode(String.self, forKey: .status)
        if let bool = try? container.decode(Bool.self, forKey: .archived) {
            archived = bool
        } else if let integer = try? container.decode(Int.self, forKey: .archived) {
            archived = integer != 0
        } else {
            archived = false
        }
        planMode = (try? container.decode(Bool.self, forKey: .planMode))
            ?? ((try? container.decode(Int.self, forKey: .planMode)).map { $0 != 0 } ?? false)
        projectID = try container.decodeIfPresent(String.self, forKey: .projectID)
        automationID = try container.decodeIfPresent(String.self, forKey: .automationID)
        automationRunID = try container.decodeIfPresent(String.self, forKey: .automationRunID)
    }
}

public struct CommandRecord: Codable, Identifiable, Hashable {
    public let id: String
    public let text: String
    public let status: String
    public let threadID: String?
    public let error: String?
    public let nativeTurnID: String?
    public init(id: String, text: String, status: String, threadID: String? = nil, error: String? = nil, nativeTurnID: String? = nil) {
        self.id=id; self.text=text; self.status=status; self.threadID=threadID; self.error=error; self.nativeTurnID=nativeTurnID
    }

    enum CodingKeys: String, CodingKey {
        case id, text, status, error
        case threadID = "thread_id"
        case nativeTurnID = "native_turn_id"
    }
}

public struct ContentPart: Codable, Hashable {
    public let type: String
    public let text: String?
    public let imageURL: String?
    public let url: String?
    public let data: String?
    public let mimeType: String?
    public let alt: String?
    public init(type: String, text: String? = nil, imageURL: String? = nil, url: String? = nil, data: String? = nil, mimeType: String? = nil, alt: String? = nil) {
        self.type=type; self.text=text; self.imageURL=imageURL; self.url=url; self.data=data; self.mimeType=mimeType
        self.alt=alt
    }

    enum CodingKeys: String, CodingKey {
        case type, text, url, src, data, alt, imageURL = "image_url", imageURLCamel = "imageUrl"
        case mimeType = "mime_type", mimeTypeCamel = "mimeType"
    }

    public init(from decoder: Decoder) throws {
        if let value = try? decoder.singleValueContainer().decode(String.self) {
            self.type = "text"
            self.text = value
            self.imageURL = nil
            self.url = nil
            self.data = nil
            self.mimeType = nil
            self.alt = nil
            return
        }
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.type = try container.decode(String.self, forKey: .type)
        self.text = try container.decodeIfPresent(String.self, forKey: .text)
        self.imageURL = Self.decodeStringOrURL(container, keys: [.imageURL, .imageURLCamel])
        self.url = Self.decodeStringOrURL(container, keys: [.url, .src])
        self.data = try container.decodeIfPresent(String.self, forKey: .data)
        self.mimeType = try container.decodeIfPresent(String.self, forKey: .mimeType)
            ?? container.decodeIfPresent(String.self, forKey: .mimeTypeCamel)
        self.alt = try container.decodeIfPresent(String.self, forKey: .alt)
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(type, forKey: .type)
        try container.encodeIfPresent(text, forKey: .text)
        try container.encodeIfPresent(imageURL, forKey: .imageURL)
        try container.encodeIfPresent(url, forKey: .url)
        try container.encodeIfPresent(data, forKey: .data)
        try container.encodeIfPresent(mimeType, forKey: .mimeType)
        try container.encodeIfPresent(alt, forKey: .alt)
    }

    private static func decodeStringOrURL(_ container: KeyedDecodingContainer<CodingKeys>, keys: [CodingKeys]) -> String? {
        for key in keys {
            if let value = try? container.decode(String.self, forKey: key) { return value }
            if let object = try? container.decode(URLValue.self, forKey: key), let value = object.url ?? object.data { return value }
        }
        return nil
    }

    public var imageSource: String? {
        let kind = type.lowercased()
        guard ["image", "input_image", "image_url"].contains(kind) || imageURL != nil || data != nil else { return nil }
        if let imageURL { return imageURL }
        if let url { return url }
        guard let data else { return nil }
        if data.hasPrefix("data:image/") { return data }
        return "data:\(mimeType ?? "image/png");base64,\(data)"
    }
}

private struct URLValue: Decodable {
    let url: String?
    let data: String?
    enum CodingKeys: String, CodingKey { case url, data }
}

public struct HistoryItem: Codable, Identifiable, Hashable {
    public let id: String
    public let type: String
    public let text: String?
    public let content: [ContentPart]?
    public let status: String?
    public let command: String?
    public let cwd: String?
    public let exitCode: Int?
    public let aggregatedOutput: String?
    public let startedAtMs: Int64?
    public let completedAtMs: Int64?
    public let previewUrl: String?
    public let mcpAppResourceUri: String?
    public let mcpAppUi: MCPAppUI?
    public init(id: String, type: String, text: String? = nil, content: [ContentPart]? = nil,
                status: String? = nil, command: String? = nil, cwd: String? = nil,
                exitCode: Int? = nil, aggregatedOutput: String? = nil,
                startedAtMs: Int64? = nil, completedAtMs: Int64? = nil,
                previewUrl: String? = nil, mcpAppResourceUri: String? = nil, mcpAppUi: MCPAppUI? = nil) {
        self.id=id; self.type=type; self.text=text; self.content=content; self.status=status; self.command=command
        self.cwd=cwd; self.exitCode=exitCode; self.aggregatedOutput=aggregatedOutput
        self.startedAtMs=startedAtMs; self.completedAtMs=completedAtMs
        self.previewUrl=previewUrl; self.mcpAppResourceUri=mcpAppResourceUri; self.mcpAppUi=mcpAppUi
    }

    enum CodingKeys: String, CodingKey {
        case id, type, text, content, status, command, cwd, exitCode, aggregatedOutput
        case startedAtMs, completedAtMs, previewUrl, mcpAppResourceUri, mcpAppUi
    }

    public var displayText: String {
        if let text, !text.isEmpty { return text }
        return content?.compactMap(\.text).joined(separator: "\n") ?? ""
    }
}

public struct MCPAppUI: Codable, Hashable {
    public let resourceUri: String?
    public init(resourceUri: String? = nil) { self.resourceUri = resourceUri }
}

public struct NativeEvent: Codable, Hashable {
    public let threadID: String?
    public let streamEpoch: Int?
    public let eventSeq: Int?
    public let kind: String?
    public let payload: EventPayload?
    public init(threadID: String? = nil, streamEpoch: Int? = nil, eventSeq: Int? = nil, kind: String? = nil, payload: EventPayload? = nil) {
        self.threadID=threadID; self.streamEpoch=streamEpoch; self.eventSeq=eventSeq; self.kind=kind; self.payload=payload
    }

    enum CodingKeys: String, CodingKey {
        case threadID = "threadId"
        case streamEpoch, eventSeq, kind, payload
    }
}

public struct EventPayload: Codable, Hashable {
    public let method: String?
    public let params: EventParams?
    public init(method: String? = nil, params: EventParams? = nil) { self.method=method; self.params=params }
}

public struct EventParams: Codable, Hashable {
    public let item: HistoryItem?
    public let itemId: String?
    public let delta: String?
    public let commandId: String?
    public let status: String?
    public init(item: HistoryItem? = nil, itemId: String? = nil, delta: String? = nil, commandId: String? = nil, status: String? = nil) {
        self.item=item; self.itemId=itemId; self.delta=delta; self.commandId=commandId; self.status=status
    }
}

public struct ThreadDetail: Codable {
    public let thread: ThreadSummary
    public let commands: [CommandRecord]
    public let native: NativeThread?
    public let events: [NativeEvent]

    public init(thread: ThreadSummary, commands: [CommandRecord] = [], native: NativeThread? = nil, events: [NativeEvent] = []) {
        self.thread = thread
        self.commands = commands
        self.native = native
        self.events = events
    }
}

public struct BranchThreadResponse: Codable {
    public let thread: ThreadSummary
    public let command: CommandRecord?
}

public struct NativeThread: Codable {
    public let thread: NativeThreadInfo?
}

public struct NativeThreadInfo: Codable {
    public let status: NativeStatus?
}

public struct NativeStatus: Codable {
    public let type: String
}

public struct HistoryResponse: Codable {
    public let data: [HistoryEntry]
    public let nextCursor: String?

    public init(data: [HistoryEntry], nextCursor: String? = nil) {
        self.data = data
        self.nextCursor = nextCursor
    }
}

public struct PreviewResponse: Codable {
    public let url: String
    public let kind: String
    public init(url: String, kind: String) { self.url = url; self.kind = kind }
}

public struct PreviewTarget: Hashable {
    public let url: URL
    public let kind: String
    public init(url: URL, kind: String) { self.url = url; self.kind = kind }
}

public struct ThreadGoal: Codable, Hashable {
    public let threadID: String
    public let objective: String
    public let status: String
    public init(threadID: String, objective: String, status: String = "active") {
        self.threadID = threadID
        self.objective = objective
        self.status = status
    }

    enum CodingKeys: String, CodingKey {
        case threadID = "threadId", objective, status
    }
}

public struct ChatAttachment: Identifiable, Hashable {
    public let id: String
    public let name: String
    public let mimeType: String
    public let relativePath: String
    public let data: Data

    public init(id: String = UUID().uuidString.lowercased(), name: String, mimeType: String,
                relativePath: String? = nil, data: Data) {
        self.id = id
        self.name = name
        self.mimeType = mimeType
        self.relativePath = relativePath ?? name
        self.data = data
    }

    public var isImage: Bool { mimeType.lowercased().hasPrefix("image/") }
}

public struct HistoryEntry: Codable {
    public let item: HistoryItem?
    public let turnId: String?
    public init(item: HistoryItem? = nil, turnId: String? = nil) { self.item=item; self.turnId=turnId }
}

public struct APIEnvelope<T: Codable>: Codable {
    public let data: T
}

public struct ModelProviderPublic: Codable, Identifiable, Hashable {
    public let id: String
    public let displayName: String
    public let baseURL: String
    public let model: String
    public let configured: Bool

    enum CodingKeys: String, CodingKey {
        case id, model, configured
        case displayName = "display_name"
        case baseURL = "base_url"
    }
}

public struct ModelTierChoice: Codable, Hashable {
    public let primaryProviderID: String?
    public let fallbackProviderID: String?

    enum CodingKeys: String, CodingKey {
        case primaryProviderID = "primary_provider_id"
        case fallbackProviderID = "fallback_provider_id"
    }
}

public struct ModelConfigResponse: Codable {
    public let providers: [ModelProviderPublic]
    public let tiers: [String: ModelTierChoice]
}
