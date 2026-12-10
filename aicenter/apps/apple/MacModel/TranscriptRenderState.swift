import AICenterCore

public struct TranscriptRenderDelta {
    public let changedItems: [HistoryItem]
    public let removedIDs: [String]
    public let order: [String]?

    public var isEmpty: Bool { changedItems.isEmpty && removedIDs.isEmpty && order == nil }

    fileprivate init(changedItems: [HistoryItem], removedIDs: [String], order: [String]?) {
        self.changedItems = changedItems
        self.removedIDs = removedIDs
        self.order = order
    }
}

public struct TranscriptRenderState {
    private var renderedItems: [String: HistoryItem] = [:]
    private var renderedOrder: [String] = []

    public init() {}

    public mutating func update(_ items: [HistoryItem]) -> TranscriptRenderDelta {
        let order = items.map(\.id)
        let currentIDs = Set(order)
        let changedItems = items.filter { renderedItems[$0.id] != $0 }
        let removedIDs = renderedOrder.filter { !currentIDs.contains($0) }
        let orderUpdate = order == renderedOrder ? nil : order

        for id in removedIDs { renderedItems.removeValue(forKey: id) }
        for item in changedItems { renderedItems[item.id] = item }
        renderedOrder = order
        return TranscriptRenderDelta(changedItems: changedItems, removedIDs: removedIDs, order: orderUpdate)
    }

    public mutating func reset() {
        renderedItems.removeAll(keepingCapacity: true)
        renderedOrder.removeAll(keepingCapacity: true)
    }
}
