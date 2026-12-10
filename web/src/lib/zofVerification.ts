import type { QueryClient } from "@tanstack/react-query";
import { authenticatedFetch, getIdentityStatus } from "./identity";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "./host";
import type { ReplyQuote } from "./replyDraft";
import { apiErrorFromResponse } from "./sessionsApi";

export const ZOF_CHECK_COMMAND = "@Zof, check this";

export interface ZofCheck {
  source_item_id: string;
  result_item_id?: string | null;
  legacy_answer_item_id?: string | null;
  repo: string;
  commit: string;
  run_id: string;
  status: "running" | "passed" | "failed" | "inconclusive";
  order_id?: string | null;
  ledger_entries?: { charge_id: string; amount_cents: number; currency: string }[];
  reason?: string | null;
  verification_run_id?: string | null;
  bundle_sha256?: string | null;
  ledger_charges?: number | null;
  duplicate_charges?: number | null;
}

/** Match the server's whole-link boundaries, including ordinary Markdown link destinations. */
export function postedCommit(text: string, repository: string): string | null {
  const links = text.matchAll(
    /(?:^|[ \t\r\n\f\v([<"'\x60])https:\/\/github\.com\/([\w.-]+\/[\w.-]+)\/commit\/([0-9a-f]{40})(?=$|[ \t\r\n\f\v)\]>"'\x60]|[.,;:!](?:$|[ \t\r\n\f\v]))/gi,
  );
  const revisions = new Set<string>();
  for (const [, repo, commit] of links) {
    if (repo.toLowerCase() !== repository.toLowerCase()) return null;
    revisions.add(commit.toLowerCase());
  }
  return revisions.size === 1 ? [...revisions][0]! : null;
}

export function zofCommandTarget(
  text: string,
  quotes: readonly Pick<ReplyQuote, "before" | "sourceItemId">[],
  repository: string | null | undefined,
  hasOtherContext: boolean,
): { itemId: string; repository: string } | { error: string } | null {
  const authored = [...quotes.map((quote) => quote.before.trim()), text.trim()].filter(Boolean);
  if (!authored.some((part) => part.toLowerCase() === ZOF_CHECK_COMMAND.toLowerCase())) return null;
  if (!repository) return { error: "Zof verification is unavailable in this session." };
  if (hasOtherContext || authored.length !== 1) {
    return {
      error: "Send the check with only one quoted message and no attachments or other context.",
    };
  }
  const quote = quotes.length === 1 ? quotes[0] : undefined;
  if (!quote?.sourceItemId) {
    return {
      error:
        "Select a posted change, choose Reply, and send @Zof, check this. You can also use the action on the message.",
    };
  }
  return { itemId: quote.sourceItemId, repository };
}

export function zofCheckViewer() {
  const identity = getIdentityStatus();
  return JSON.stringify([
    getOmnigentServerIdentity() ?? getOmnigentHostGeneration(),
    identity.kind,
    identity.kind === "signedIn" ? identity.userId : null,
  ]);
}

export const zofCheckItemKey = (sessionId: string, itemId: string) =>
  ["zof-check", sessionId, itemId] as const;

export const zofCheckKey = (
  sessionId: string,
  itemId: string,
  repository: string,
  viewer = zofCheckViewer(),
) => [...zofCheckItemKey(sessionId, itemId), repository.toLowerCase(), viewer] as const;

async function requestCheck(
  sessionId: string,
  itemId: string,
  repository: string,
  method: "GET" | "POST",
  signal?: AbortSignal,
) {
  const path = `/v1/sessions/${encodeURIComponent(sessionId)}/items/${encodeURIComponent(itemId)}/zof-check`;
  const response = await authenticatedFetch(path, { method, signal });
  if (method === "GET" && response.status === 404) return null;
  if (!response.ok) throw await apiErrorFromResponse(response);
  const check = (await response.json()) as ZofCheck | null;
  if (
    check?.source_item_id !== itemId ||
    typeof check.repo !== "string" ||
    check.repo.toLowerCase() !== repository.toLowerCase()
  )
    throw new Error("The Zof receipt does not match this message and repository.");
  return check;
}

export function getZofCheck(
  sessionId: string,
  itemId: string,
  repository: string,
  signal?: AbortSignal,
) {
  return requestCheck(sessionId, itemId, repository, "GET", signal);
}

/** Share one submission between the message action and either composer. */
export async function startZofCheck(
  client: QueryClient,
  sessionId: string,
  itemId: string,
  repository: string,
): Promise<ZofCheck> {
  const key = zofCheckKey(sessionId, itemId, repository);
  const existing = client.getQueryState<ZofCheck | null>(key);
  if (
    existing?.status === "success" &&
    existing.data &&
    existing.fetchStatus === "idle" &&
    !existing.isInvalidated
  )
    return existing.data;
  return client.fetchQuery({
    queryKey: ["start", ...key],
    staleTime: 0,
    retry: false,
    queryFn: async () => {
      await client.cancelQueries({ queryKey: key, exact: true });
      const submitted = (await requestCheck(sessionId, itemId, repository, "POST"))!;
      // A repeated start may return a terminal run. Authenticate its receipt through
      // the same item-scoped read used for history before putting it on screen.
      const check =
        submitted.status === "running"
          ? submitted
          : await getZofCheck(sessionId, itemId, repository);
      if (!check) throw new Error("The Zof receipt does not match this message.");
      client.setQueryData(key, check);
      return check;
    },
  });
}
