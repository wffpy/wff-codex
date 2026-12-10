import Foundation

public final class ConversationProjection {
    public private(set) var items: [String: HistoryItem] = [:]
    public private(set) var lastSeenSequence = 0
    public private(set) var streamEpoch = 1
    private var orderedItemsCache: [HistoryItem]?
    private var pendingDeltas: [String: String] = [:]

    public init() {}

    public func replace(with history: [HistoryEntry], epoch: Int = 1, sequence: Int = 0) {
        items.removeAll(keepingCapacity: true)
        orderedItemsCache = nil
        pendingDeltas.removeAll(keepingCapacity: true)
        history.compactMap(\.item).forEach { merge($0) }
        streamEpoch = epoch
        lastSeenSequence = sequence
    }

    public func merge(_ item: HistoryItem) {
        orderedItemsCache = nil
        pendingDeltas.removeValue(forKey: item.id)
        guard item.type != "reasoning" else {
            items.removeValue(forKey: item.id)
            return
        }
        items[item.id] = item
    }

    @discardableResult
    public func apply(_ event: NativeEvent) -> Bool {
        guard event.streamEpoch == nil || event.streamEpoch == streamEpoch else { return false }
        if let sequence = event.eventSeq, sequence > lastSeenSequence { lastSeenSequence = sequence }
        guard let payload = event.payload else { return false }
        switch payload.method {
        case "item/started", "item/completed":
            guard let item = payload.params?.item else { return false }
            merge(item)
            return true
        case "item/agentMessage/delta":
            guard let itemID = payload.params?.itemId, let delta = payload.params?.delta else { return false }
            guard let existing = items[itemID], existing.type == "agentMessage" else { return false }
            pendingDeltas[itemID, default: ""].append(contentsOf: delta)
            return false
        default:
            return false
        }
    }

    public var hasPendingDeltas: Bool { !pendingDeltas.isEmpty }

    @discardableResult
    public func flushPendingDeltas() -> Bool {
        guard !pendingDeltas.isEmpty else { return false }
        let deltas = pendingDeltas
        pendingDeltas.removeAll(keepingCapacity: true)

        var changed = false
        for (itemID, delta) in deltas {
            guard let existing = items[itemID], existing.type == "agentMessage" else { continue }
            items[itemID] = HistoryItem(id: existing.id, type: existing.type,
                                        text: (existing.text ?? "") + delta,
                                        content: existing.content, status: existing.status,
                                        command: existing.command, cwd: existing.cwd,
                                        exitCode: existing.exitCode,
                                        aggregatedOutput: existing.aggregatedOutput,
                                        startedAtMs: existing.startedAtMs,
                                        completedAtMs: existing.completedAtMs,
                                        previewUrl: existing.previewUrl,
                                        mcpAppResourceUri: existing.mcpAppResourceUri,
                                        mcpAppUi: existing.mcpAppUi)
            changed = true
        }
        if changed { orderedItemsCache = nil }
        return changed
    }

    public var orderedItems: [HistoryItem] {
        if let orderedItemsCache { return orderedItemsCache }
        let ordered = items.values.filter { $0.type != "reasoning" }.sorted {
            ($0.startedAtMs ?? $0.completedAtMs ?? 0) < ($1.startedAtMs ?? $1.completedAtMs ?? 0)
        }
        orderedItemsCache = ordered
        return ordered
    }
}
