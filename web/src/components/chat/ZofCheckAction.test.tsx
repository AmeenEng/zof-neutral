import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import * as identity from "@/lib/identity";
import { type ZofCheck, ZOF_CHECK_COMMAND, zofCheckKey } from "@/lib/zofVerification";
import { handleSessionEvent, initChatStore } from "@/store/chatStore";
import { parseEvent } from "@/lib/sse";
import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import { useZofTranscriptBlocks, ZofCheckAction, ZofCheckScope } from "./ZofCheckAction";
import { BubbleView } from "./chatBubbleParts";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { buildBubbles } from "@/lib/renderItems";
import type { AnyBlock } from "@/lib/blocks";

const repository = "demo/payments";
const commit = "a".repeat(40);
const url = `https://github.com/${repository}/commit/${commit}`;
const base: ZofCheck = {
  source_item_id: "posted-id",
  repo: repository,
  commit,
  run_id: "run-1",
  status: "running",
};
const clients: QueryClient[] = [];
afterEach(() => {
  cleanup();
  for (const client of clients.splice(0)) client.clear();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

function view(repo: string | null, writer: boolean, text = url) {
  const client = new QueryClient();
  clients.push(client);
  const component = (configuredRepo: string | null) => (
    <QueryClientProvider client={client}>
      <ZofCheckScope sessionId="s" repository={configuredRepo} canStart={writer}>
        <ZofCheckAction text={text} itemId="posted-id" />
      </ZofCheckScope>
    </QueryClientProvider>
  );
  const rendered = render(component(repo));
  return (nextRepo: string | null) => rendered.rerender(component(nextRepo));
}

it("adds no controls or status reads when unconfigured or on a foreign repository", () => {
  const fetch = vi.spyOn(identity, "authenticatedFetch");
  const update = view(null, true);
  update("other/payments");
  expect(screen.queryByRole("button")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it("a reader can inspect an existing check and cannot start one", async () => {
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValue(new Response(null, { status: 404 }));
  view(repository, false);
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("button", { name: ZOF_CHECK_COMMAND })).toBeNull();
});

it("polls only the running request, recovers a terminal receipt, and stops", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(new Response(null, { status: 404 }))
    .mockResolvedValueOnce(Response.json(base))
    .mockResolvedValueOnce(Response.json({ ...base, status: "passed" }));
  view(repository, true);
  const button = screen.getByRole("button", { name: ZOF_CHECK_COMMAND });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  await screen.findByText("Zof · Checking…");
  await act(() => vi.advanceTimersByTimeAsync(4050));
  expect(await screen.findByText("Zof · Passed")).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(9000));
  expect(fetch.mock.calls.map(([, options]) => options?.method)).toEqual(["GET", "POST", "GET"]);
});

it("disabling verification stops polling, and the run is available on return", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockImplementation(async () => Response.json(base));
  const update = view(repository, true);
  await screen.findByText("Zof · Checking…");
  update(null);
  await act(() => vi.advanceTimersByTimeAsync(9000));
  expect(fetch).toHaveBeenCalledTimes(1);
  update(repository);
  expect(screen.queryByText("Zof · Checking…")).toBeNull();
  expect(await screen.findByText("Zof · Checking…")).toBeTruthy();
});

it.each(["passed", "failed"] as const)(
  "shows only the recorded order and ledger rows for a %s check",
  async (status) => {
    const entries = [{ charge_id: "charge-1", amount_cents: 4900, currency: "USD" }];
    if (status === "failed") entries.push({ ...entries[0]!, charge_id: "charge-2" });
    vi.spyOn(identity, "authenticatedFetch").mockResolvedValueOnce(
      Response.json({
        ...base,
        status,
        order_id: "order-1",
        ledger_entries: entries,
        ledger_charges: entries.length,
        duplicate_charges: entries.length - 1,
        bundle_sha256: "receipt-digest",
      }),
    );
    view(repository, false);
    const summary = await screen.findByText(status === "passed" ? "Zof · Passed" : "Zof · Failed");
    fireEvent.click(summary);
    expect(screen.getByText("order-1")).toBeTruthy();
    expect(screen.getByRole("list", { name: "Charge ledger" }).children).toHaveLength(
      entries.length,
    );
    expect(screen.getByText("charge-1").parentElement).toHaveTextContent("USD 49.00");
    expect(screen.getByText(commit)).toBeTruthy();
    expect(
      screen.getByText(
        status === "passed" ? "Total charged: USD 49.00" : "Total charged: USD 98.00",
      ),
    ).toBeTruthy();
    expect(screen.getByText("receipt-digest")).toBeTruthy();
    expect(screen.queryByText("charge-2") !== null).toBe(status === "failed");
  },
);

it("explains an inconclusive result without inventing ledger entries", async () => {
  vi.spyOn(identity, "authenticatedFetch").mockResolvedValueOnce(
    Response.json({ ...base, status: "inconclusive", reason: "Evidence unavailable." }),
  );
  view(repository, false);
  fireEvent.click(await screen.findByText("Zof · Inconclusive"));
  expect(screen.getByText("Evidence unavailable.")).toBeTruthy();
  expect(screen.queryByRole("list")).toBeNull();
});

it("updates an already-open reader when a different person starts and completes the check", async () => {
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(new Response(null, { status: 404 }))
    .mockResolvedValueOnce(Response.json(base))
    .mockResolvedValueOnce(Response.json({ ...base, status: "passed" }));
  view(repository, false);
  initChatStore(clients.at(-1)!);
  await waitFor(() =>
    expect(clients.at(-1)!.getQueryData(zofCheckKey("s", "posted-id", repository))).toBeNull(),
  );
  const event = parseEvent("response.output_item.done", {
    item: {
      type: "resource_event",
      event_type: "zof.verification",
      resource_type: "zof_check",
      resource_id: "posted-id",
    },
  });
  expect(event).toBeTruthy();
  act(() => handleSessionEvent(event!, "different-session"));
  expect(fetch).toHaveBeenCalledTimes(1);
  act(() => handleSessionEvent(event!, "s"));
  expect(await screen.findByText("Zof · Checking…")).toBeTruthy();
  act(() => handleSessionEvent(event!, "s"));
  expect(await screen.findByText("Zof · Passed")).toBeTruthy();
  expect(fetch.mock.calls.map(([, options]) => options?.method)).toEqual(["GET", "GET", "GET"]);
});

it("opens the authenticated receipt from a reloaded Zof reply without mounting the original post", async () => {
  const source = "b".repeat(32);
  const request = vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
    Response.json({
      ...base,
      status: "passed",
      source_item_id: source,
      bundle_sha256: "recorded-digest",
    }),
  );
  const client = new QueryClient();
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <ZofCheckScope sessionId="reopened" repository={repository} canStart={false}>
        <FilePathAwareMessageResponse>{`Zof · Passed\n\n[View verification receipt](#zof-receipt-${source})`}</FilePathAwareMessageResponse>
      </ZofCheckScope>
    </QueryClientProvider>,
  );
  expect(request).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "View verification receipt" }));
  expect(await screen.findByRole("dialog", { name: "Verification receipt" })).toBeTruthy();
  expect(await screen.findByText("recorded-digest")).toBeTruthy();
  expect(request).toHaveBeenCalledExactlyOnceWith(
    `/v1/sessions/reopened/items/${source}/zof-check`,
    expect.objectContaining({ method: "GET" }),
  );
});

it("refetches a missing run on returning to a room after its live marker was missed", async () => {
  const request = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(new Response(null, { status: 404 }))
    .mockImplementation(async () => Response.json({ ...base, status: "passed" }));
  const update = view(repository, false);
  await waitFor(() =>
    expect(clients.at(-1)!.getQueryData(zofCheckKey("s", "posted-id", repository))).toBeNull(),
  );
  update(null);
  update(repository);
  expect(await screen.findByText("Zof · Passed")).toBeTruthy();
  update(null);
  update(repository);
  expect(screen.queryByText("Zof · Passed")).toBeNull();
  expect(await screen.findByText("Zof · Passed")).toBeTruthy();
  expect(request.mock.calls.map(([, options]) => options?.method)).toEqual(["GET", "GET", "GET"]);
});

function CheckedTranscript({ blocks }: { blocks: AnyBlock[] }) {
  const visible = useZofTranscriptBlocks(blocks, "room");
  const bubbles = buildBubbles(visible, null);
  return (
    <>
      {bubbles.map((bubble) => {
        if (bubble.kind === "zof_receipt")
          return <BubbleView key={bubble.itemId} bubble={bubble} />;
        if (bubble.kind === "assistant")
          return (
            <div key={bubble.stableId}>
              {bubble.items.map((item) =>
                item.kind === "text" ? (
                  <FilePathAwareMessageResponse key={item.itemId ?? item.text}>
                    {item.text}
                  </FilePathAwareMessageResponse>
                ) : null,
              )}
            </div>
          );
        return null;
      })}
    </>
  );
}

const savedMarker = {
  id: "actual-result",
  type: "resource_event",
  status: "completed",
  response_id: "marker-turn",
  event_type: "zof.verification",
  resource_type: "zof_check",
  resource_id: "posted-id",
  resource: { status: "passed", reason: "Forged marker verdict" },
};

it("reads pending and terminal receipt references from live events and saved history", () => {
  const pending = { ...savedMarker, id: "pending-item", resource: { terminal: false } };
  const terminal = { ...savedMarker, resource: { terminal: true } };
  const update = { type: "zof_check_updated", sourceItemId: savedMarker.resource_id };
  expect(parseEvent("response.output_item.done", { item: pending })).toEqual(update);
  expect(parseEvent("response.output_item.done", { item: terminal })).toEqual({
    ...update,
    resultItemId: terminal.id,
  });
  const blocks = itemsToBlocks([pending, terminal]);
  expect(blocks).toMatchObject([
    {
      type: "zof_receipt",
      sourceItemId: savedMarker.resource_id,
      ctx: { itemId: terminal.id },
    },
  ]);
  expect(blocks[0]).not.toHaveProperty("receipt");
});

function renderCheckedTranscript(blocks: AnyBlock[], configured = true) {
  const client = new QueryClient();
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <ZofCheckScope sessionId="room" repository={configured ? repository : null} canStart={false}>
        <CheckedTranscript blocks={blocks} />
      </ZofCheckScope>
    </QueryClientProvider>,
  );
}

it("renders the verified room receipt once, discards marker claims, and preserves unrelated Zof advisory text", async () => {
  const fetch = vi.spyOn(identity, "authenticatedFetch").mockImplementation(async () =>
    Response.json({
      ...base,
      status: "failed",
      result_item_id: "actual-result",
      legacy_answer_item_id: "older-companion",
      reason: "Authenticated lost-response evidence",
      bundle_sha256: "sha-of-evidence",
    }),
  );
  const advice = {
    type: "message",
    role: "assistant",
    model: "Zof",
    origin: "zof_verification",
    response_id: "advisory",
    status: "completed",
    id: "ordinary",
    content: [{ type: "output_text", text: "Ordinary Zof advisory" }],
  };
  renderCheckedTranscript(
    itemsToBlocks([
      advice,
      { ...savedMarker, id: "copied-id" },
      savedMarker,
      {
        ...advice,
        id: "older-companion",
        response_id: "marker-turn",
        content: [{ type: "output_text", text: "Legacy duplicate" }],
      },
    ]),
  );
  expect(await screen.findByRole("region", { name: "Zof verification result" })).toHaveTextContent(
    "Zof · Failed",
  );
  expect(screen.getByText("Authenticated lost-response evidence")).toBeTruthy();
  expect(screen.getByText("Ordinary Zof advisory")).toBeTruthy();
  expect(screen.queryByText("Legacy duplicate")).toBeNull();
  expect(screen.queryByText("Forged marker verdict")).toBeNull();
  expect(screen.getAllByRole("region", { name: "Zof verification result" })).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "View verification receipt" }));
  await waitFor(() =>
    expect(screen.getByRole("dialog", { name: "Verification receipt" })).toHaveTextContent(
      "sha-of-evidence",
    ),
  );
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenLastCalledWith(
    "/v1/sessions/room/items/posted-id/zof-check",
    expect.objectContaining({ method: "GET" }),
  );
});

it.each([
  ["disabled", false, base],
  ["missing", true, null],
  ["different marker", true, { ...base, status: "passed", result_item_id: "not-this-marker" }],
  [
    "different source",
    true,
    { ...base, status: "passed", source_item_id: "other-post", result_item_id: "actual-result" },
  ],
  ["running", true, { ...base, status: "running", result_item_id: "actual-result" }],
] as const)(
  "does not attribute a verification result when %s",
  async (_case, configured, reply) => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValue(reply ? Response.json(reply) : new Response(null, { status: 404 }));
    renderCheckedTranscript(itemsToBlocks([savedMarker]), configured);
    if (configured)
      await waitFor(() =>
        expect(
          clients.at(-1)!.getQueryState(zofCheckKey("room", "posted-id", repository))?.status,
        ).toBe(_case === "different source" ? "error" : "success"),
      );
    else expect(fetch).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Zof verification result" })).toBeNull();
    expect(screen.queryByText("Forged marker verdict")).toBeNull();
  },
);

it.each(["repository", "viewer", "refused read"] as const)(
  "removes private receipt details from the reopened room, post and dialog on a changed %s",
  async (change) => {
    const client = new QueryClient();
    clients.push(client);
    const blocks = itemsToBlocks([savedMarker]);
    const viewer = vi
      .spyOn(identity, "getIdentityStatus")
      .mockReturnValue({ kind: "signedIn", userId: "reader-a" });
    const receipt = {
      ...base,
      status: "passed",
      result_item_id: "actual-result",
      order_id: "private-order",
    };
    let refused = false;
    const request = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async () =>
        change === "repository" || !refused
          ? Response.json(receipt)
          : Response.json({ detail: "Permission denied" }, { status: 403 }),
      );
    const room = (repo: string) => (
      <QueryClientProvider client={client}>
        <ZofCheckScope sessionId="room" repository={repo} canStart={false}>
          <ZofCheckAction itemId="posted-id" text={url} />
          <CheckedTranscript blocks={blocks} />
        </ZofCheckScope>
      </QueryClientProvider>
    );
    const page = render(room(repository));
    await screen.findByRole("region", { name: "Zof verification result" });
    fireEvent.click(screen.getByRole("button", { name: "View verification receipt" }));
    await waitFor(() => expect(screen.getByRole("dialog")).toHaveTextContent("private-order"));
    const before = request.mock.calls.length;
    refused = true;
    if (change === "refused read") {
      await act(() => client.invalidateQueries({ queryKey: ["zof-check", "room", "posted-id"] }));
    } else {
      if (change === "viewer") viewer.mockReturnValue({ kind: "signedIn", userId: "reader-b" });
      page.rerender(room(change === "repository" ? "other/payments" : repository));
    }
    await waitFor(() => expect(screen.queryAllByText("private-order")).toHaveLength(0));
    expect(screen.queryAllByText("Zof · Passed")).toHaveLength(0);
    expect(request.mock.calls.length).toBeGreaterThan(before);
    expect(request.mock.calls.every(([, init]) => init?.method === "GET")).toBe(true);
  },
);

it.each([false, true])(
  "protects a legacy receipt on a denied history read (marker loaded: %s)",
  async (withMarker) => {
    const source = "a".repeat(32);
    const markerId = "b".repeat(32);
    const link = `[View verification receipt](#zof-receipt-${source})`;
    const answer = {
      id: "c".repeat(32),
      response_id: markerId,
      status: "completed",
      type: "message",
      role: "assistant",
      agent: "Zof",
      content: [
        {
          type: "output_text",
          text: `Zof · Failed — payment retry after a lost response\n\n\`${repository}\` at \`${commit}\`\n\nRun \`old-run\`\n\nOrder \`legacy-private-order\`\n\n${link}`,
        },
      ],
    };
    const advice = {
      ...answer,
      id: "advisory",
      response_id: "regular",
      content: [{ type: "output_text", text: `Ordinary advice with a link. ${link}` }],
    };
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async () => new Response(null, { status: 403 }));
    renderCheckedTranscript(
      itemsToBlocks([
        ...(withMarker
          ? [{ ...savedMarker, id: markerId, response_id: markerId, resource_id: source }]
          : []),
        answer,
        advice,
      ]),
    );
    expect(screen.queryByText(/legacy-private-order/)).toBeNull();
    expect(screen.getByText(/Ordinary advice with a link/)).toBeTruthy();
    if (withMarker) {
      await waitFor(() =>
        expect(clients.at(-1)!.getQueryState(zofCheckKey("room", source, repository))?.status).toBe(
          "error",
        ),
      );
      expect(screen.queryByText(/legacy-private-order/)).toBeNull();
    } else {
      const links = screen.getAllByRole("button", { name: "View verification receipt" });
      expect(links).toHaveLength(2);
      expect(fetch).not.toHaveBeenCalled();
      fireEvent.click(links[0]!);
      expect(await screen.findByText("Receipt unavailable.")).toBeTruthy();
      expect(screen.queryByText(/legacy-private-order/)).toBeNull();
    }
  },
);
