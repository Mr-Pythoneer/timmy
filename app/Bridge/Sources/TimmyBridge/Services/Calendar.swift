import EventKit
import Foundation

/// `calendar_events {start, end}` (seconds since 1970): events in that range, repeating ones included.
/// The first call makes macOS ask the user for calendar access and waits for the answer. Read-only.
/// Titles and places go to the caller only; the log gets counts.
enum CalendarService {
    static let maxEvents = 200

    static var status: String {
        switch EKEventStore.authorizationStatus(for: .event) {
        case .fullAccess: return "granted"
        case .writeOnly, .denied: return "denied"
        case .restricted: return "restricted"
        case .notDetermined: return "not_determined"
        @unknown default: return "unknown"
        }
    }

    static func events(_ p: Params) throws -> JSONObject {
        let start = try p.requireDouble("start"), end = try p.requireDouble("end")
        guard end > start, end - start <= 100 * 86_400 else {
            throw BridgeError.badRequest("end must be after start, at most 100 days later")
        }
        if status == "not_determined" { ask() }
        guard status == "granted" else {
            throw BridgeError.permissionDenied("calendar access is \(status)")
        }
        let store = EKEventStore()
        let found = store.events(matching: store.predicateForEvents(
            withStart: Date(timeIntervalSince1970: start), end: Date(timeIntervalSince1970: end), calendars: nil))
            .filter { e in
                e.status != .canceled
                    && !(e.attendees ?? []).contains { $0.isCurrentUser && $0.participantStatus == .declined }
            }
            .sorted { $0.startDate < $1.startDate }
        log("calendar_events: \(found.count) events, \(store.calendars(for: .event).count) calendars")
        return [
            "events": found.prefix(maxEvents).map { e in
                [
                    "title": e.title ?? "", "start": e.startDate.timeIntervalSince1970,
                    "end": e.endDate.timeIntervalSince1970, "all_day": e.isAllDay,
                    "location": e.location ?? "", "calendar": e.calendar?.title ?? "",
                    // so the core can tell Ledger's own subscription and the calendars picked in Ledger
                    "calendar_id": e.calendar?.calendarIdentifier ?? "", "uid": e.calendarItemExternalIdentifier ?? "",
                    "writable": e.calendar?.allowsContentModifications ?? false,
                ] as JSONObject
            },
            "truncated": found.count > maxEvents,
        ]
    }

    /// Show macOS's own question and wait (up to 60 s) for the answer.
    private static func ask() {
        log("calendar: asking for permission")
        let answered = DispatchSemaphore(value: 0)
        let store = EKEventStore()
        store.requestFullAccessToEvents { ok, error in
            log("calendar permission: \(ok ? "granted" : "not granted")\(error.map { " (\($0.localizedDescription))" } ?? "")")
            answered.signal()
        }
        _ = answered.wait(timeout: .now() + 60)
        withExtendedLifetime(store) {}
    }
}
