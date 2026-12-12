/**
 * Artificial Analysis Stirrup-faithful tool extension for Pi.
 *
 * Exposes ONLY:
 *  - web_search: calls ax0s-web-retrieval /v1/search with benchmark contamination filtering
 *  - web_fetch: calls fixed 15s trafilatura text extractor (aa_stirrup_fetch.py)
 *
 * Enforces AA's 25-turn cap and records exact per-call search duration and payload size in details.
 */
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const execFileAsync = promisify(execFile);

const SEARCH_BASE = process.env.AA_SEARCH_BASE || "http://127.0.0.1:8890";
const SEARCH_PROVIDER = process.env.AA_SEARCH_PROVIDER || "ax0s";
const KEENABLE_KEY = process.env.AA_KEENABLE_KEY || "";
const SEARCH_EXCERPTS = (process.env.AA_SEARCH_EXCERPTS ?? "true") !== "false";
const SEARCH_FUSE = (process.env.AA_SEARCH_FUSE ?? "false") !== "false";
const SEARCH_MAX_RESULTS = Number(process.env.AA_SEARCH_MAX_RESULTS || "10");
const SEARCH_EXCERPT_CHARS = Number(process.env.AA_SEARCH_EXCERPT_CHARS || "1600");
const SEARCH_MAX_PAYLOAD_CHARS = Number(process.env.AA_SEARCH_MAX_PAYLOAD_CHARS || "28000");
const SEARCH_FORMAT = process.env.AA_SEARCH_FORMAT || "compact";
const FETCH_SCRIPT = process.env.AA_FETCH_SCRIPT || "/home/chris/code/ax0s-web-retrieval/benchmarks/aa_stirrup_fetch.py";
const APP_DIR = process.env.AA_APP_DIR || "/home/chris/code/ax0s-web-retrieval/app";

const EXCLUDE_DOMAINS = [
	"huggingface.co",
	"kaggle.com",
	"artificialanalysis.ai",
	"openaipublic.blob.core.windows.net",
];
const BLOCKED_SUBSTRINGS = [
	"browse_comp",
	"browsecomp",
	"deepsearchqa",
	"dsqa-full",
	"aa-omniscience",
	"simple-evals",
];

function isContaminated(url: string, title: string, snippet: string): boolean {
	const hay = `${url} ${title} ${snippet}`.toLowerCase();
	return BLOCKED_SUBSTRINGS.some((s) => hay.includes(s));
}

function formatSearchResponse(data: any): string {
	const q0 = data?.queries?.[0];
	if (!q0) return "No search results returned.";
	const results = (q0.results || []).filter(
		(r: any) => !isContaminated(r.url || "", r.title || "", r.snippet || ""),
	);
	if (SEARCH_FORMAT === "json") {
		const raw = JSON.stringify({ outcome: q0.outcome, results });
		return raw.length > SEARCH_MAX_PAYLOAD_CHARS ? raw.slice(0, SEARCH_MAX_PAYLOAD_CHARS) + "\n...[truncated]" : raw;
	}
	if (!results.length) {
		return `Search returned 0 results (outcome=${q0.outcome || "empty"}). Try rephrasing or broadening the query.`;
	}
	const blocks: string[] = [];
	for (const r of results) {
		const excerpts: string[] = Array.isArray(r.excerpts) ? r.excerpts.filter(Boolean) : [];
		const body = excerpts.length ? excerpts.join("\n") : (r.snippet || "");
		const pub = r.published_at ? ` (${r.published_at})` : "";
		blocks.push(`[${r.rank || "?"}] ${r.title || ""}${pub}\nURL: ${r.url || ""}\n${body}`.trim());
	}
	const out = blocks.join("\n\n---\n\n");
	return out.length > SEARCH_MAX_PAYLOAD_CHARS ? out.slice(0, SEARCH_MAX_PAYLOAD_CHARS) + "\n...[truncated]" : out;
}

const WebSearchParams = SEARCH_FUSE
	? Type.Object({
			queries: Type.Array(Type.String(), {
				minItems: 1,
				maxItems: 2,
				description:
					"1 to 2 complementary search queries executed in parallel and fused into one ranked 10-result set (keywords, quoted phrases, or site: operators). Use 1 query for simple lookups and 2 distinct angles for multi-clue research.",
			}),
			objective: Type.Optional(
				Type.String({
					description:
						"Natural-language goal describing the exact facts or passages needed; used to focus returned excerpts.",
				}),
			),
		})
	: Type.Object({
			query: Type.String({ description: "Search query string (keywords, phrases, or operators like site:)" }),
			objective: Type.Optional(
				Type.String({ description: "Optional natural-language goal describing what facts or passages to focus excerpts on" }),
			),
		});

const WebFetchParams = Type.Object({
	url: Type.String({ description: "Full HTTP or HTTPS URL of a web page to fetch and extract as markdown" }),
});

export default function (pi: ExtensionAPI) {
	let turnCount = 0;
	pi.on("turn_start", async () => {
		turnCount += 1;
	});

	function turnNote(): string {
		const rem = 25 - turnCount;
		if (rem <= 1) {
			return "\n\n[Notice: This is the last turn. Output your final answer now without calling more tools.]";
		}
		if (rem <= 5) {
			return `\n\n[Notice: You have ${rem} turns remaining. Converge and provide your final answer soon.]`;
		}
		return "";
	}

	pi.registerTool({
		name: "web_search",
		label: "Web Search",
		description: SEARCH_FUSE
			? "Search the web with 1 to 2 complementary queries in parallel, fused into one deduplicated ranked 10-result list with URLs, titles, and focused page excerpts."
			: "Search the web and return top 10 ranked results with URLs, titles, and focused page excerpts.",
		parameters: WebSearchParams,
		async execute(_toolCallId, params: any) {
			const t0 = performance.now();
			const qList: string[] = Array.isArray(params.queries)
				? params.queries.map((x: any) => String(x || "").trim()).filter(Boolean).slice(0, 2)
				: [String(params.query || "").trim()].filter(Boolean);
			const qLabel = qList.join(" | ");
			try {
				if (SEARCH_PROVIDER === "raw_keenable_pro" || SEARCH_PROVIDER === "raw_keenable_realtime") {
					const kmode = SEARCH_PROVIDER === "raw_keenable_realtime" ? "realtime" : "pro";
					const resp = await fetch("https://api.keenable.ai/v1/search", {
						method: "POST",
						headers: {
							"content-type": "application/json",
							"X-API-KEY": KEENABLE_KEY,
							"X-Keenable-Title": "ax0s-bench-cal/0.1",
						},
						body: JSON.stringify({ query: qList[0] || "", mode: kmode }),
						signal: AbortSignal.timeout(15_000),
					});
					const elapsedMs = Math.round(performance.now() - t0);
					if (!resp.ok) {
						return {
							content: [{ type: "text", text: `Search HTTP ${resp.status}` }],
							details: { tool: "web_search", query: qLabel, elapsed_ms: elapsedMs, ok: false, status: resp.status },
						};
					}
					const kdata: any = await resp.json();
					const kresults = (kdata?.results || [])
						.filter((r: any) => {
							const u = String(r.url || "").toLowerCase();
							if (EXCLUDE_DOMAINS.some((d) => u.includes(d))) return false;
							return !isContaminated(r.url || "", r.title || "", r.snippet || "");
						})
						.slice(0, 10);
					const raw = JSON.stringify({ query: kdata.query, results: kresults });
					const out = raw.length > 40000 ? raw.slice(0, 40000) + "\n...[truncated]" : raw;
					return {
						content: [{ type: "text", text: out + turnNote() }],
						details: {
							tool: "web_search",
							query: qLabel,
							elapsed_ms: elapsedMs,
							outcome: "ok",
							n_results: kresults.length,
							payload_chars: out.length,
							ok: true,
						},
					};
				}
				const body: Record<string, any> = {
					queries: qList,
					max_results: SEARCH_MAX_RESULTS,
					excerpts: SEARCH_EXCERPTS,
					excerpt_chars: SEARCH_EXCERPT_CHARS,
					exclude_domains: EXCLUDE_DOMAINS,
					fuse: SEARCH_FUSE && qList.length > 1,
				};
				if (params.objective) body.objective = params.objective;
				const resp = await fetch(`${SEARCH_BASE}/v1/search`, {
					method: "POST",
					headers: { "content-type": "application/json" },
					body: JSON.stringify(body),
					signal: AbortSignal.timeout(30_000),
				});
				const elapsedMs = Math.round(performance.now() - t0);
				if (!resp.ok) {
					const errText = await resp.text().catch(() => "");
					return {
						content: [{ type: "text", text: `Search HTTP ${resp.status}: ${errText.slice(0, 300)}` }],
						details: { tool: "web_search", query: qLabel, queries: qList, elapsed_ms: elapsedMs, ok: false, status: resp.status },
					};
				}
				const data = await resp.json();
				const formatted = formatSearchResponse(data);
				const q0 = data?.queries?.[0];
				return {
					content: [{ type: "text", text: formatted + turnNote() }],
					details: {
						tool: "web_search",
						query: qLabel,
						queries: qList,
						objective: params.objective || null,
						elapsed_ms: elapsedMs,
						gateway_ms: data?.duration_ms ?? null,
						outcome: q0?.outcome ?? null,
						n_results: q0?.results?.length ?? 0,
						payload_chars: formatted.length,
						ok: true,
					},
				};
			} catch (err: any) {
				const elapsedMs = Math.round(performance.now() - t0);
				return {
					content: [{ type: "text", text: `Search error: ${String(err?.message || err).slice(0, 300)}` }],
					details: { tool: "web_search", query: qLabel, queries: qList, elapsed_ms: elapsedMs, ok: false },
				};
			}
		},
	});

	pi.registerTool({
		name: "web_fetch",
		label: "Web Fetch",
		description:
			"Fetch a specific HTTP/HTTPS URL and extract its main text as markdown (15s timeout). Use when a search excerpt does not contain the full detail you need.",
		parameters: WebFetchParams,
		async execute(_toolCallId, params) {
			const t0 = performance.now();
			try {
				const { stdout } = await execFileAsync(
					"uv",
					["run", "--frozen", "python", FETCH_SCRIPT, params.url],
					{ cwd: APP_DIR, timeout: 20_000, maxBuffer: 4 * 1024 * 1024 },
				);
				const elapsedMs = Math.round(performance.now() - t0);
				return {
					content: [{ type: "text", text: stdout.trim() || "<web_fetch><error>Empty output</error></web_fetch>" }],
					details: { tool: "web_fetch", url: params.url, elapsed_ms: elapsedMs, payload_chars: stdout.length, ok: true },
				};
			} catch (err: any) {
				const elapsedMs = Math.round(performance.now() - t0);
				return {
					content: [
						{
							type: "text",
							text: `<web_fetch><url>${params.url}</url><error>${String(err?.message || err).slice(0, 300)}</error></web_fetch>`,
						},
					],
					details: { tool: "web_fetch", url: params.url, elapsed_ms: elapsedMs, ok: false },
				};
			}
		},
	});
}
