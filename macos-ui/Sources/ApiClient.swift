import Foundation

struct ApiCommandRequest: Encodable {
    let command: String
}

struct ApiCommandExecResponse: Decodable {
    let stdout: String
    let stderr: String
    let exit_code: Int
}

struct ApiCommandStartResponse: Decodable {
    let job_id: String
}

struct ApiJobStatusResponse: Decodable {
    let job_id: String
    let status: String
    let exit_code: Int?
    let error: String?
    let logs: [String]
    let next_offset: Int
    let progress: [String: AnyCodable]?
}

struct AnyCodable: Decodable {
    let value: Any

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if let v = try? container.decode(String.self) {
            value = v
        } else if let v = try? container.decode(Int.self) {
            value = v
        } else if let v = try? container.decode(Double.self) {
            value = v
        } else if let v = try? container.decode(Bool.self) {
            value = v
        } else if let v = try? container.decode([String: AnyCodable].self) {
            value = v.mapValues { $0.value }
        } else if let v = try? container.decode([AnyCodable].self) {
            value = v.map { $0.value }
        } else {
            value = ""
        }
    }
}

final class ApiClient {
    private let baseUrl: URL
    private let session: URLSession

    init(baseUrl: String) {
        self.baseUrl = URL(string: baseUrl) ?? URL(string: "http://127.0.0.1:8088")!
        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 15
        cfg.timeoutIntervalForResource = 60
        self.session = URLSession(configuration: cfg)
    }

    func exec(command: String) async throws -> ApiCommandExecResponse {
        let req = ApiCommandRequest(command: command)
        return try await post(path: "/command/exec", body: req, response: ApiCommandExecResponse.self)
    }

    func runAndWait(command: String, timeoutSeconds: TimeInterval = 120) async throws -> ApiCommandExecResponse {
        let startResp = try await start(command: command)
        var offset = 0
        var stdout = ""
        var stderr = ""
        let deadline = Date().addingTimeInterval(timeoutSeconds)

        while Date() < deadline {
            let status = try await jobStatus(jobId: startResp.job_id, offset: offset)
            offset = status.next_offset
            for line in status.logs {
                if line.hasPrefix("[stdout] ") {
                    stdout += String(line.dropFirst(9))
                } else if line.hasPrefix("[stderr] ") {
                    stderr += String(line.dropFirst(9))
                } else {
                    stdout += line
                }
            }
            if status.status != "running" {
                let code = status.exit_code ?? (status.status == "done" ? 0 : 1)
                return ApiCommandExecResponse(stdout: stdout, stderr: stderr, exit_code: code)
            }
            try await Task.sleep(nanoseconds: 600_000_000)
        }
        throw URLError(.timedOut)
    }

    func start(command: String) async throws -> ApiCommandStartResponse {
        let req = ApiCommandRequest(command: command)
        return try await post(path: "/command", body: req, response: ApiCommandStartResponse.self)
    }

    func jobStatus(jobId: String, offset: Int) async throws -> ApiJobStatusResponse {
        let url = urlFor(path: "/jobs/\(jobId)?offset=\(offset)")
        let (data, resp) = try await session.data(from: url)
        guard let http = resp as? HTTPURLResponse else {
            throw URLError(.badServerResponse)
        }
        guard (200..<300).contains(http.statusCode) else {
            throw URLError(.badServerResponse)
        }
        return try JSONDecoder().decode(ApiJobStatusResponse.self, from: data)
    }

    func cancel(jobId: String) async throws {
        _ = try await post(path: "/jobs/\(jobId)/cancel", body: [String: String](), response: [String: Bool].self)
    }

    private func urlFor(path: String) -> URL {
        var s = baseUrl.absoluteString
        if !s.hasSuffix("/") { s += "/" }
        s += path.hasPrefix("/") ? String(path.dropFirst()) : path
        return URL(string: s) ?? baseUrl
    }

    private func post<T: Encodable, R: Decodable>(path: String, body: T, response: R.Type) async throws -> R {
        let url = urlFor(path: path)
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONEncoder().encode(body)
        let (data, resp) = try await session.data(for: req)
        guard let http = resp as? HTTPURLResponse else {
            throw URLError(.badServerResponse)
        }
        guard (200..<300).contains(http.statusCode) else {
            throw URLError(.badServerResponse)
        }
        return try JSONDecoder().decode(R.self, from: data)
    }
}
