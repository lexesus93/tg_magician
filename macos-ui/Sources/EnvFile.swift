import Foundation

struct EnvLine: Identifiable {
    let id = UUID()
    var raw: String
    var key: String?
    var value: String?
    var isKV: Bool { key != nil }
}

struct EnvFile {
    var lines: [EnvLine]

    static func load(from url: URL) throws -> EnvFile {
        let s = try String(contentsOf: url, encoding: .utf8)
        let rawLines = s.split(whereSeparator: \.isNewline).map(String.init)
        let parsed = rawLines.map { line -> EnvLine in
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty || trimmed.hasPrefix("#") {
                return EnvLine(raw: line, key: nil, value: nil)
            }
            if let eq = line.firstIndex(of: "=") {
                let k = String(line[..<eq]).trimmingCharacters(in: .whitespaces)
                let v = String(line[line.index(after: eq)...]).trimmingCharacters(in: .whitespaces)
                return EnvLine(raw: line, key: k.isEmpty ? nil : k, value: v)
            }
            return EnvLine(raw: line, key: nil, value: nil)
        }
        return EnvFile(lines: parsed)
    }

    func save(to url: URL) throws {
        let out = lines.map { line -> String in
            if let k = line.key {
                return "\(k)=\(line.value ?? "")"
            }
            return line.raw
        }.joined(separator: "\n") + "\n"
        try out.write(to: url, atomically: true, encoding: .utf8)
    }

    mutating func upsert(key: String, value: String) {
        if let idx = lines.firstIndex(where: { $0.key == key }) {
            lines[idx].key = key
            lines[idx].value = value
            lines[idx].raw = "\(key)=\(value)"
        } else {
            lines.append(EnvLine(raw: "\(key)=\(value)", key: key, value: value))
        }
    }
}

