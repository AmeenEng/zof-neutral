import { createContext, useContext, useMemo, useState, type ReactNode } from "react";
import { queryOptions, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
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
} from "@/lib/zofVerification";

interface Scope {
  sessionId: string;
  repository: string;
  canStart: boolean;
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
  const value = useMemo(
    () => (sessionId && repository ? { sessionId, repository, canStart } : null),
    [sessionId, repository, canStart],
  );
  return <ZofScope.Provider value={value}>{children}</ZofScope.Provider>;
}

export function ZofCheckAction({ itemId, text }: { itemId: string; text: string }) {
  const scope = useContext(ZofScope);
  if (!scope || !postedCommit(text, scope.repository)) return null;
  return <PostedCheck key={`${scope.sessionId}:${itemId}`} scope={scope} itemId={itemId} />;
}

function checkOptions(sessionId: string, itemId: string) {
  return queryOptions({
    queryKey: zofCheckKey(sessionId, itemId),
    queryFn: ({ signal }) => getZofCheck(sessionId, itemId, signal),
    // A reader may have missed a room event while disconnected. Only terminal receipts are immutable.
    staleTime: ({ state }) => (state.data && state.data.status !== "running" ? Infinity : 0),
    retry: false,
    refetchInterval: ({ state }) =>
      state.status !== "error" && state.data?.status === "running" ? 4000 : false,
  });
}

function usePostedCheck(sessionId: string, itemId: string) {
  return useQuery(checkOptions(sessionId, itemId));
}

export function useZofTranscriptBlocks(
  blocks: AnyBlock[],
  sessionId: string | null,
  repository?: string | null,
) {
  const scope = useContext(ZofScope);
  const enabled =
    repository === undefined ? !!scope && scope.sessionId === sessionId : !!repository;
  const sources = useMemo(() => {
    if (!enabled || !sessionId) return [];
    return [
      ...new Set(
        blocks.flatMap((block) => (block.type === "zof_receipt" ? [block.sourceItemId] : [])),
      ),
    ];
  }, [blocks, enabled, sessionId]);
  const checks = useQueries({
    queries: sources.map((source) => checkOptions(sessionId!, source)),
    combine: (results) =>
      results.map((result, index) =>
        result.data?.source_item_id === sources[index] ? result.data : null,
      ),
  });
  return useMemo(() => {
    if (!blocks.some((block) => block.type === "zof_receipt")) return blocks;
    const results = new Map(
      checks.flatMap((check) =>
        check?.result_item_id && check.status !== "running"
          ? [[check.result_item_id, check] as const]
          : [],
      ),
    );
    const legacy = new Set<string>();
    for (const block of blocks) {
      if (block.type !== "zof_receipt" || !block.ctx.itemId) continue;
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
      } else if (!(
        block.type === "text_done" &&
        block.ctx.itemId &&
        legacy.has(block.ctx.itemId)
      )) {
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
      {open && <ReceiptDialog sessionId={scope.sessionId} itemId={itemId} />}
    </Dialog>
  );
}

function ReceiptDialog({ sessionId, itemId }: { sessionId: string; itemId: string }) {
  const check = usePostedCheck(sessionId, itemId);
  return (
    <DialogContent className="max-h-[85dvh] overflow-y-auto">
      <DialogHeader>
        <DialogTitle>Verification receipt</DialogTitle>
        <DialogDescription>
          {check.data
            ? checkLabel(check.data)
            : check.isPending
              ? "Loading receipt…"
              : "Receipt unavailable."}
        </DialogDescription>
      </DialogHeader>
      {check.data && <ReceiptDetails check={check.data} />}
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

function PostedCheck({ scope: { sessionId, canStart }, itemId }: { scope: Scope; itemId: string }) {
  const client = useQueryClient();
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);
  const check = usePostedCheck(sessionId, itemId);
  const start = async () => {
    setStarting(true);
    setStartError(null);
    try {
      await startZofCheck(client, sessionId, itemId);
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
      {check.data && <CheckReceipt check={check.data} />}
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
      ) : !check.data && canStart ? (
        <Button
          type="button"
          size="sm"
          variant="ghost"
          disabled={check.isPending || starting}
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
