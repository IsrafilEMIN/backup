import { execFile } from "node:child_process";

type Ui = { notify(message: string, type: "info" | "warning" | "error"): void };
type Context = { ui?: Ui; agent?: { kind?: string } };
type StartEvent = { reason?: string } | undefined;
type Api = { on(event: "session_start", handler: (event: StartEvent, ctx: Context) => Promise<void>): void };

const STATUS_TIMEOUT_MS = 2000;
const DID_NOT_ANSWER = "backup status did not answer";

function statusArgs(): string[] {
	const args = ["status", "--published"];
	const file = process.env.BACKUP_STATUS_FILE;
	if (file) args.push(file);
	args.push("--json");
	return args;
}

function runStatus(): Promise<{ code: number; stdout: string }> {
	const command = process.env.BACKUP_BIN || "backup";
	const { promise, resolve, reject } = Promise.withResolvers<{ code: number; stdout: string }>();
	execFile(
		command,
		statusArgs(),
		{ encoding: "utf8", timeout: STATUS_TIMEOUT_MS, killSignal: "SIGKILL", maxBuffer: 65536 },
		(error, stdout) => {
			if (!error) {
				resolve({ code: 0, stdout: String(stdout ?? "") });
				return;
			}
			const code = "code" in error ? error.code : undefined;
			if (typeof code === "number") {
				resolve({ code, stdout: String(stdout ?? "") });
				return;
			}
			reject(error);
		},
	);
	return promise;
}

function parseMessages(data: unknown): string[] | undefined {
	if (typeof data !== "object" || data === null) return undefined;
	if (!("format" in data) || data.format !== 1) return undefined;
	if (!("program" in data) || data.program !== "backup") return undefined;
	if (!("messages" in data) || !Array.isArray(data.messages)) return undefined;
	const lines: string[] = [];
	for (const item of data.messages) {
		if (typeof item !== "object" || item === null) return undefined;
		if (!("text" in item) || typeof item.text !== "string" || item.text.trim() === "") return undefined;
		const text = item.text.trim();
		const action = "do" in item && typeof item.do === "string" ? item.do.trim() : "";
		lines.push(action ? `${text} (${action})` : text);
	}
	return lines;
}

export default function (pi: Api) {
	pi.on("session_start", async (_event, ctx) => {
		const notify = (message: string) => {
			try {
				ctx?.ui?.notify(message, "warning");
			} catch {}
		};
		try {
			if (ctx?.agent?.kind === "sub") return;
			const result = await runStatus();
			if (result.code !== 0 && result.code !== 1) {
				notify(DID_NOT_ANSWER);
				return;
			}
			let data: unknown;
			try {
				data = JSON.parse(result.stdout);
			} catch {
				notify(DID_NOT_ANSWER);
				return;
			}
			const lines = parseMessages(data);
			if (lines === undefined || (result.code === 0) !== (lines.length === 0)) {
				notify(DID_NOT_ANSWER);
				return;
			}
			for (const line of lines) notify(line);
		} catch {
			notify(DID_NOT_ANSWER);
		}
	});
}
