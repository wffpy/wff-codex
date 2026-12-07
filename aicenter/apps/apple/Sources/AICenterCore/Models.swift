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
    public let projectID: String?
    public let automationID: String?
    public let automationRunID: String?
    public init(id: String, title: String, workspace: String, profile: String, status: String,
                projectID: String? = nil, automationID: String? = nil, automationRunID: String? = nil) {
        self.id=id; self.title=title; self.workspace=workspace; self.profile=profile; self.status=status
        self.projectID=projectID; self.automationID=automationID; self.automationRunID=automationRunID
    }

    enum CodingKeys: String, CodingKey {
        case id, title, workspace, profile, status
        case projectID = "project_id"
        case automationID = "automation_id"
        case automationRunID = "automation_run_id"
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
    public init(type: String, text: String? = nil) { self.type=type; self.text=text }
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
    public init(id: String, type: String, text: String? = nil, content: [ContentPart]? = nil,
                status: String? = nil, command: String? = nil, cwd: String? = nil,
                exitCode: Int? = nil, aggregatedOutput: String? = nil,
                startedAtMs: Int64? = nil, completedAtMs: Int64? = nil) {
        self.id=id; self.type=type; self.text=text; self.content=content; self.status=status; self.command=command
        self.cwd=cwd; self.exitCode=exitCode; self.aggregatedOutput=aggregatedOutput
        self.startedAtMs=startedAtMs; self.completedAtMs=completedAtMs
    }

    enum CodingKeys: String, CodingKey {
        case id, type, text, content, status, command, cwd, exitCode, aggregatedOutput
        case startedAtMs, completedAtMs
    }

    public var displayText: String {
        if let text, !text.isEmpty { return text }
        return content?.compactMap(\.text).joined(separator: "\n") ?? ""
    }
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
}

public struct HistoryEntry: Codable {
    public let item: HistoryItem?
    public let turnId: String?
    public init(item: HistoryItem? = nil, turnId: String? = nil) { self.item=item; self.turnId=turnId }
}

public struct APIEnvelope<T: Codable>: Codable {
    public let data: T
}
