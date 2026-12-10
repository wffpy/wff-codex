import Foundation
import AICenterCore

do {
        let projection = ConversationProjection()
        let item = HistoryItem(id: "assistant-1", type: "agentMessage", text: "hello", content: nil,
                               status: nil, command: nil, cwd: nil, exitCode: nil, aggregatedOutput: nil,
                               startedAtMs: 1, completedAtMs: 2)
        projection.replace(with: [HistoryEntry(item: item, turnId: "turn-1")])
        let event = NativeEvent(threadID: "thread-1", streamEpoch: 1, eventSeq: 1, kind: "native",
                                payload: EventPayload(method: "item/agentMessage/delta",
                                                      params: EventParams(item: nil, itemId: item.id, delta: " world", commandId: nil, status: nil)))
        projection.apply(event)
        projection.flushPendingDeltas()
        precondition(projection.orderedItems.first?.displayText == "hello world")
        print("AICenterMacSmoke: projection and delta merge passed")
}
