import {
  createContext,
  useContext,
  useMemo,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { queryOptions, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { subscribeIdentity } from "@/lib/identity";
import type { AnyBlock } from "@/lib/blocks";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  type ZofCheck,
  getZofCheck,
  postedCommit,
  startZofCheck,
  ZOF_CHECK_COMMAND,
  zofCheckKey,
  zofCheckViewer,
} from "@/lib/zofVerification";

interface Scope {
  sessionId: string;
  repository: string;
  canStart: boolean;
  viewer: string;
}

const ZofScope = createContext<Scope | null>(null);
const sourceItems = new WeakMap<Element, string>();

/** Only a mounted chat action can supply a stored item, even when authored Markdown contains HTML. */
export function selectedZofItem(range: Range): string | undefined {
  const node = range.commonAncestorContainer;
  const element = node.nodeType === Node.ELEMENT_NODE ? (node as Element) : node.parentElement;
  const post = element?.closest("[data-reply-source]");
  for (const marker of post?.querySelectorAll("[data-zof-source-item]") ?? []) {
    const itemId = sourceItems.get(marker);
    if (itemId) return itemId;
  }
  return undefined;
}

export function ZofCheckScope({
  sessionId,
  repository,
  canStart,
  children,
}: {
  sessionId: string | null;
  repository?: string | null;
  canStart: boolean;
  children: ReactNode;
}) {
  const viewer = useSyncExternalStore(subscribeIdentity, zofCheckViewer);
  const value = useMemo(
    () => (sessionId && repository ? { sessionId, repository, canStart, viewer } : null),
    [sessionId, repository, canStart, viewer],
  );
  return <ZofScope.Provider value={value}>{children}</ZofScope.Provider>;
}

export function ZofCheckAction({ itemId, text }: { itemId: string; text: string }) {
  const scope = useContext(ZofScope);
  if (!scope || !postedCommit(text, scope.repository)) return null;
  return (
    <PostedCheck
      key={JSON.stringify(zofCheckKey(scope.sessionId, itemId, scope.repository, scope.viewer))}
      scope={scope}
      itemId={itemId}
    />
  );
}

function checkOptions(sessionId: string, itemId: string, repository: string, viewer: string) {
  return queryOptions({
    queryKey: zofCheckKey(sessionId, itemId, repository, viewer),
    queryFn: ({ signal }) => getZofCheck(sessionId, itemId, repository, signal),
    // A reader may have missed a room event while disconnected. Only terminal receipts are immutable.
    staleTime: ({ state }) => (state.data && state.data.status !== "running" ? Infinity : 0),
    refetchOnMount: "always",
    retry: false,
    refetchInterval: ({ state }) =>
      state.status !== "error" && state.data?.status === "running" ? 4000 : false,
  });
}

function currentReceipt(result: {
  data?: ZofCheck | null;
  isSuccess: boolean;
  isFetchedAfterMount: boolean;
}) {
  return result.isSuccess && result.isFetchedAfterMount ? result.data : null;
}

// The former writer repeated the receipt in a Markdown answer. A page of history can
// contain that answer without the marker; only its authenticated link is safe to render.
function legacyReceiptLink(text: string): string | undefined {
  if (
    !/^Zof · (?:Passed|Failed|Inconclusive) — payment retry after a lost response\n\n`[\w.-]+\/[\w.-]+` at `[a-f0-9]{40}`\n\nRun `/.test(
      text,
    )
  )
    return;
  return text.match(/\n\n(\[View verification receipt\]\(#zof-receipt-[a-f0-9]{32}\))$/)?.[1];
}

export function useZofTranscriptBlocks(
  blocks: AnyBlock[],
  sessionId: string | null,
  repository?: string | null,
) {
  const scope = useContext(ZofScope);
  const viewer = useSyncExternalStore(subscribeIdentity, zofCheckViewer);
  const selectedRepo =
    repository === undefined
      ? scope?.sessionId === sessionId
        ? scope?.repository
        : null
      : repository;
  const sources = useMemo(() => {
    if (!selectedRepo || !sessionId) return [];
    return [
      ...new Set(
        blocks.flatMap((block) => (block.type === "zof_receipt" ? [block.sourceItemId] : [])),
      ),
    ];
  }, [blocks, selectedRepo, sessionId]);
  const checks = useQueries({
    queries: sources.map((source) => checkOptions(sessionId!, source, selectedRepo!, viewer)),
    combine: (results) => results.map(currentReceipt),
  });
  return useMemo(() => {
    if (
      !blocks.some(
        (block) =>
          block.type === "zof_receipt" ||
          (block.type === "text_done" && block.fullText.startsWith("Zof · ")),
      )
    )
      return blocks;
    const results = new Map(
      checks.flatMap((check) =>
        check?.result_item_id && check.status !== "running"
          ? [[check.result_item_id, check] as const]
          : [],
      ),
    );
    const markers = new Set<string>();
    const legacy = new Set<string>();
    for (const block of blocks) {
      if (block.type !== "zof_receipt" || !block.ctx.itemId) continue;
      markers.add(block.ctx.itemId);
      const check = results.get(block.ctx.itemId);
      if (check?.source_item_id === block.sourceItemId && check.legacy_answer_item_id)
        legacy.add(check.legacy_answer_item_id);
    }
    const visible: AnyBlock[] = [];
    for (const block of blocks) {
      if (block.type === "zof_receipt") {
        const check = block.ctx.itemId && results.get(block.ctx.itemId);
        if (check && check.source_item_id === block.sourceItemId)
          visible.push({ ...block, receipt: check });
      } else {
        if (block.type === "text_done") {
          if (block.ctx.itemId && legacy.has(block.ctx.itemId)) continue;
          const link = legacyReceiptLink(block.fullText);
          if (link) {
            if (!markers.has(block.ctx.responseId))
              visible.push({ ...block, fullText: link, hasCodeBlocks: false });
            continue;
          }
        }
        visible.push(block);
      }
    }
    return visible;
  }, [blocks, checks]);
}

export function ZofResultMessage({ check }: { check: ZofCheck }) {
  return (
    <section aria-label="Zof verification result" className="min-w-0 max-w-full space-y-2">
      <h3 className="text-sm font-semibold">{checkLabel(check)}</h3>
      <p className="text-sm">Payment retry after a lost response</p>
      <ReceiptDetails check={check} />
      <ZofReceiptLink itemId={check.source_item_id}>View verification receipt</ZofReceiptLink>
    </section>
  );
}

export function ZofReceiptLink({ itemId, children }: { itemId: string; children: ReactNode }) {
  const scope = useContext(ZofScope);
  const [open, setOpen] = useState(false);
  if (!scope) return null;
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <button type="button" className="cursor-pointer text-primary underline underline-offset-2">
          {children}
        </button>
      </DialogTrigger>
      {open && <ReceiptDialog scope={scope} itemId={itemId} />}
    </Dialog>
  );
}

function ReceiptDialog({ scope, itemId }: { scope: Scope; itemId: string }) {
  const check = useQuery(checkOptions(scope.sessionId, itemId, scope.repository, scope.viewer));
  const receipt = currentReceipt(check);
  return (
    <DialogContent className="max-h-[85dvh] overflow-y-auto">
      <DialogHeader>
        <DialogTitle>Verification receipt</DialogTitle>
        <DialogDescription>
          {receipt
            ? checkLabel(receipt)
            : check.isFetching
              ? "Loading receipt…"
              : "Receipt unavailable."}
        </DialogDescription>
      </DialogHeader>
      {receipt && <ReceiptDetails check={receipt} />}
      {check.isError && (
        <div role="alert">
          {check.error.message}{" "}
          <Button variant="ghost" onClick={() => void check.refetch()}>
            Retry
          </Button>
        </div>
      )}
    </DialogContent>
  );
}

function PostedCheck({
  scope: { sessionId, repository, viewer, canStart },
  itemId,
}: {
  scope: Scope;
  itemId: string;
}) {
  const client = useQueryClient();
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);
  const check = useQuery(checkOptions(sessionId, itemId, repository, viewer));
  const receipt = currentReceipt(check);
  const start = async () => {
    setStarting(true);
    setStartError(null);
    try {
      await startZofCheck(client, sessionId, itemId, repository);
    } catch (error) {
      setStartError(error instanceof Error ? error.message : "Could not start the Zof check.");
    } finally {
      setStarting(false);
    }
  };
  return (
    <div
      data-zof-source-item=""
      ref={(marker) => {
        if (marker) sourceItems.set(marker, itemId);
      }}
      className="inline-flex flex-wrap items-center gap-1 text-xs text-muted-foreground"
    >
      {receipt && <CheckReceipt check={receipt} />}
      {check.isError ? (
        <Button
          type="button"
          size="sm"
          variant="ghost"
          title={check.error.message}
          onClick={() => void check.refetch()}
        >
          Retry Zof status
        </Button>
      ) : !receipt && canStart ? (
        <Button
          type="button"
          size="sm"
          variant="ghost"
          disabled={!check.isFetchedAfterMount || check.isPending || starting}
          onClick={() => void start()}
        >
          {starting ? "Requesting check…" : ZOF_CHECK_COMMAND}
        </Button>
      ) : null}
      {startError && <span role="alert">{startError}</span>}
    </div>
  );
}

function checkLabel(check: ZofCheck): string {
  return check.status === "running"
    ? "Zof · Checking…"
    : "Zof · " + check.status[0]!.toUpperCase() + check.status.slice(1);
}

function CheckReceipt({ check }: { check: ZofCheck }) {
  if (check.status === "running") return <span role="status">{checkLabel(check)}</span>;
  return (
    <details className="max-w-full text-left">
      <summary className="cursor-pointer select-none py-1">{checkLabel(check)}</summary>
      <ReceiptDetails check={check} />
    </details>
  );
}

function ReceiptDetails({ check }: { check: ZofCheck }) {
  const totals = new Map<string, number>();
  for (const entry of check.ledger_entries ?? []) {
    totals.set(entry.currency, (totals.get(entry.currency) ?? 0) + entry.amount_cents);
  }
  return (
    <div className="mb-1 min-w-0 space-y-1 break-words">
      <p className="break-all">
        <code>{check.repo}</code> at <code>{check.commit}</code>
      </p>
      {check.reason && <p>{check.reason}</p>}
      {check.order_id && (
        <p>
          Order <code>{check.order_id}</code>
        </p>
      )}
      {check.ledger_charges != null && check.duplicate_charges != null && (
        <p>
          Ledger charges: {check.ledger_charges}. Duplicate charges: {check.duplicate_charges}.
        </p>
      )}
      {!!check.ledger_entries?.length && (
        <ul aria-label="Charge ledger" className="space-y-1">
          {check.ledger_entries.map((entry) => (
            <li key={entry.charge_id}>
              <code>{entry.charge_id}</code> · {entry.currency}{" "}
              {(entry.amount_cents / 100).toFixed(2)}
            </li>
          ))}
        </ul>
      )}
      {Array.from(totals, ([currency, cents]) => (
        <p key={currency}>
          Total charged: {currency} {(cents / 100).toFixed(2)}
        </p>
      ))}
      <p>
        Run <code>{check.run_id}</code>
      </p>
      {check.verification_run_id && (
        <p>
          Verification <code>{check.verification_run_id}</code>
        </p>
      )}
      {check.bundle_sha256 && (
        <p className="break-all">
          Evidence SHA-256 <code>{check.bundle_sha256}</code>
        </p>
      )}
    </div>
  );
}
