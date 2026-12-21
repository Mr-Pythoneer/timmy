import Foundation

// Wire format (docs/phase2-contracts.md, "Bridge protocol"), one JSON object per line:
//   request  {"v":1,"id":N,"method":"…","params":{…}}
//   reply    {"v":1,"id":N,"ok":true,"result":{…}}
//            {"v":1,"id":N,"ok":false,"error":{"code":"…","message":"…"}}

typealias JSONObject = [String: Any]

let protocolVersion = 1

/// Error codes are fixed by the contract: permission_denied, bad_ref,
/// user_active, not_found, bad_request, internal.
struct BridgeError: Error, CustomStringConvertible {
    let code: String
    let message: String

    var description: String { "\(code): \(message)" }

    static func permissionDenied(_ m: String) -> BridgeError { .init(code: "permission_denied", message: m) }
    static func badRef(_ m: String) -> BridgeError { .init(code: "bad_ref", message: m) }
    static func userActive(_ m: String) -> BridgeError { .init(code: "user_active", message: m) }
    static func notFound(_ m: String) -> BridgeError { .init(code: "not_found", message: m) }
    static func badRequest(_ m: String) -> BridgeError { .init(code: "bad_request", message: m) }
    static func internalError(_ m: String) -> BridgeError { .init(code: "internal", message: m) }
}

/// Typed access to a request's "params" object.
struct Params {
    let raw: JSONObject

    func has(_ k: String) -> Bool { raw[k] != nil && !(raw[k] is NSNull) }

    func string(_ k: String) -> String? { raw[k] as? String }

    func requireString(_ k: String) throws -> String {
        guard let s = raw[k] as? String else { throw BridgeError.badRequest("missing string param '\(k)'") }
        return s
    }

    func int(_ k: String) -> Int? {
        guard let d = double(k), d == d.rounded(), abs(d) < 1e15 else { return nil }
        return Int(d)
    }

    func requireInt(_ k: String) throws -> Int {
        guard let v = int(k) else { throw BridgeError.badRequest("missing integer param '\(k)'") }
        return v
    }

    func double(_ k: String) -> Double? {
        if let n = raw[k] as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() {
            let d = n.doubleValue
            return d.isFinite ? d : nil
        }
        return nil
    }

    func requireDouble(_ k: String) throws -> Double {
        guard let v = double(k) else { throw BridgeError.badRequest("missing number param '\(k)'") }
        return v
    }

    func bool(_ k: String) -> Bool? { raw[k] as? Bool }

    func doubles(_ k: String) -> [Double]? {
        guard let arr = raw[k] as? [NSNumber] else { return nil }
        let ds = arr.map { $0.doubleValue }
        return ds.allSatisfy { $0.isFinite } ? ds : nil
    }

    func strings(_ k: String) -> [String]? { raw[k] as? [String] }
}

enum Wire {
    static func encode(_ obj: JSONObject) -> Data {
        // Values are built by us, so this only fails on a bug; fall back to an internal error.
        if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.withoutEscapingSlashes]) {
            return data + Data([0x0A])
        }
        let fallback: JSONObject = [
            "v": protocolVersion, "id": obj["id"] ?? NSNull(), "ok": false,
            "error": ["code": "internal", "message": "result was not JSON-serializable"],
        ]
        return (try! JSONSerialization.data(withJSONObject: fallback)) + Data([0x0A])
    }

    static func ok(id: Any, result: JSONObject) -> Data {
        encode(["v": protocolVersion, "id": id, "ok": true, "result": result])
    }

    static func error(id: Any, _ err: BridgeError) -> Data {
        encode(["v": protocolVersion, "id": id, "ok": false,
                "error": ["code": err.code, "message": err.message]])
    }
}
