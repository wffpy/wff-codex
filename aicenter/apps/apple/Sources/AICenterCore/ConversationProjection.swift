import Foundation

public final class ConversationProjection {
    public private(set) var items: [String: HistoryItem] = [:]
    public private(set) var lastSeenSequence = 0
    public private(set) var streamEpoch = 1

    public init() {}

    public func replace(with history: [HistoryEntry], epoch: Int = 1, sequence: Int = 0) {
        items.removeAll(keepingCapacity: true)
        history.compactMap(\.item).forEach { items[$0.id] = $0 }
        streamEpoch = epoch
        lastSeenSequence = sequence
    }

    public func merge(_ item: HistoryItem) {
        items[item.id] = item
    }

    public func apply(_ event: NativeEvent) {
        guard event.streamEpoch == nil || event.streamEpoch == streamEpoch else { return }
        if let sequence = event.eventSeq, sequence > lastSeenSequence { lastSeenSequence = sequence }
        guard let payload = event.payload else { return }
        switch payload.method {
        case "item/started", "item/completed":
            if let item = payload.params?.item { merge(item) }
        case "item/agentMessage/delta":
            guard let itemID = payload.params?.itemId, let delta = payload.params?.delta else { return }
            guard let existing = items[itemID], existing.type == "agentMessage" else { return }
            let merged = HistoryItem(id: existing.id, type: existing.type,
                                     text: (existing.text ?? "") + delta,
                                     content: existing.content, status: existing.status,
                                     command: existing.command, cwd: existing.cwd,
                                     exitCode: existing.exitCode,
                                     aggregatedOutput: existing.aggregatedOutput,
                                     startedAtMs: existing.startedAtMs,
                                     completedAtMs: existing.completedAtMs)
            items[itemID] = merged
        default:
            break
        }
    }

    public var orderedItems: [HistoryItem] {
        items.values.sorted {
            ($0.startedAtMs ?? $0.completedAtMs ?? 0) < ($1.startedAtMs ?? $1.completedAtMs ?? 0)
        }
    }
}
