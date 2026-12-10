import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type * as IdentityModule from "@/lib/identity";
import { BlockStream } from "@/lib/blockStream";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { buildBubbles } from "@/lib/renderItems";
import { parseEvent } from "@/lib/sse";
import { useChatStore } from "@/store/chatStore";
import { BubbleView } from "./chatBubbleParts";
import { ConversationScopeContext } from "./conversationScope";

const viewer = vi.hoisted(() => ({
  identity: { kind: "signedIn", userId: "editor-a" } as const,
  fetch: vi.fn(),
}));
vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof IdentityModule>()),
  authenticatedFetch: viewer.fetch,
  getIdentityStatus: () => viewer.identity,
  fetchSignedInUserId: async () => viewer.identity.userId,
}));

const ref = "ref_" + "a1B-".repeat(9);
const item = {
  id: "notice-1",
  response_id: "response-1",
  status: "completed",
  type: "resource_event",
  event_type: "session.resource.created",
  resource_type: "zof_workspace_answer",
  resource_id: "input-1",
  resource: { ref },
};
beforeEach(() => {
  useChatStore.setState({ conversationId: "main-room" });
  viewer.fetch.mockReset();
});
afterEach(cleanup);

it.each(["history", "live"] as const)(
  "shows the private answer reference from %s in its own pane",
  async (source) => {
    const record = {
      ...item,
      resource: { ...item.resource, text: "ignored wire text", url: "https://example.invalid" },
    };
    const event = parseEvent("response.output_item.done", { item: record });
    const blocks =
      source === "history"
        ? itemsToBlocks([record], "side-room")
        : new BlockStream().reduceSync(event ? [event] : [], "side-room");
    expect(JSON.stringify(blocks)).not.toContain("ignored wire text");
    const bubbles = buildBubbles(blocks, null);
    render(
      <ConversationScopeContext.Provider value="side-room">
        {bubbles.map((bubble) => (
          <BubbleView key={item.id} bubble={bubble} />
        ))}
      </ConversationScopeContext.Provider>,
    );
    const button = screen.getByRole("button", { name: "View private workspace answer" });
    expect(screen.queryByText("ignored wire text")).toBeNull();
    expect(viewer.fetch).not.toHaveBeenCalled();
    viewer.fetch.mockResolvedValue(Response.json({ answer: "Authorized answer" }));
    fireEvent.click(button);
    expect(await screen.findByText("Authorized answer")).toBeInTheDocument();
    expect(viewer.fetch).toHaveBeenCalledWith(
      `/v1/sessions/side-room/zof/workspace-answers/${ref}`,
      expect.anything(),
    );
  },
);

it.each([
  { resource: { ref: "../" + ref } },
  { resource: { ref: "short" } },
  { resource: { ref: "r".repeat(1025) } },
  { resource: { ref: ref + "\n" } },
  { resource_id: "" },
  { event_type: "session.resource.deleted" },
  { resource_type: "terminal" },
])("skips malformed or unrelated references on both paths", (fields) => {
  const record = { ...item, ...fields };
  expect(itemsToBlocks([record], "side-room")).toEqual([]);
  expect(parseEvent("response.output_item.done", { item: record })).toBeNull();
});

it.each(["history", "live"] as const)(
  "withholds a %s marker when its room is no longer displayed",
  (source) => {
    const event = parseEvent("response.output_item.done", { item });
    const blocks =
      source === "history"
        ? itemsToBlocks([item], "side-room")
        : new BlockStream().reduceSync(event ? [event] : [], "side-room");
    const [bubble] = buildBubbles(blocks, null);
    expect(bubble).toBeDefined();
    render(
      <ConversationScopeContext.Provider value="other-room">
        <BubbleView bubble={bubble!} />
      </ConversationScopeContext.Provider>,
    );
    expect(screen.queryByRole("button", { name: "View private workspace answer" })).toBeNull();
    expect(viewer.fetch).not.toHaveBeenCalled();
  },
);
