import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as identity from "./identity";
import {
  appendReplyQuote,
  restoreReplyDraft,
  serializeReplyDraft,
  snapshotReplyDraft,
} from "./replyDraft";
import { appendQuoteToDocument, unweaveReplyDraft } from "./replyDraftDocument";
import {
  getZofCheck,
  postedCommit,
  startZofCheck,
  ZOF_CHECK_COMMAND,
  zofCheckKey,
  zofCommandTarget,
} from "./zofVerification";

const repo = "demo/payments";
const sha = "a".repeat(40);
const url = `https://github.com/${repo}/commit/${sha}`;
const command = ZOF_CHECK_COMMAND;
afterEach(() => vi.restoreAllMocks());

describe("the posted revision", () => {
  it("accepts repeated references to the same immutable revision, including Markdown", () => {
    expect(postedCommit(`[change](${url})\n${url.toUpperCase()}.`, repo)).toBe(sha);
  });
  it.each([
    ["branch", url.replace(`commit/${sha}`, "tree/main")],
    ["abbreviated SHA", url.slice(0, -1)],
    ["query", url + "?token=secret"],
    ["fragment", url + "#comments"],
    ["trailing slash", url + "/"],
    ["non-GitHub host", url.replace("github.com", "github.com.test")],
    ["wrong scheme", url.replace("https:", "http:")],
    ["embedded link", "x" + url],
    ["non-ASCII boundary", "\u00a0" + url],
    ["foreign repository", url.replace(repo, "other/payments")],
    ["two distinct revisions", url + " " + url.replace(sha, "b".repeat(40))],
    ["two repositories", url + " " + url.replace(repo, "other/payments")],
  ])("rejects %s", (_, text) => expect(postedCommit(text, repo)).toBeNull());
});

describe("explicitly addressing Zof", () => {
  it("asks for a selected post and never turns a quoted sentence into a target ID", () => {
    expect(zofCommandTarget(command, [], repo, false)).toMatchObject({
      error: expect.stringMatching(/Select a posted change/),
    });
    expect(zofCommandTarget(command, [{ before: "" }], repo, false)).toHaveProperty("error");
    expect(
      zofCommandTarget(
        command,
        [
          { before: "", sourceItemId: "a" },
          { before: "", sourceItemId: "b" },
        ],
        repo,
        false,
      ),
    ).toHaveProperty("error");
    expect(
      zofCommandTarget(command, [{ before: "", sourceItemId: "a" }], repo, true),
    ).toHaveProperty("error");
    expect(zofCommandTarget(command, [], null, false)).toMatchObject({
      error: expect.stringMatching(/unavailable/),
    });
    expect(zofCommandTarget(command + " please", [], repo, false)).toBeNull();
  });
  it.each(["textarea", "CodeMirror"])(
    "preserves the actual post ID through %s and restoring the draft",
    (engine) => {
      const initial =
        engine === "textarea"
          ? appendReplyQuote({ text: "" }, "See my change", "posted-item")
          : unweaveReplyDraft(appendQuoteToDocument("", "See my change", "posted-item"));
      const draft = { ...initial, text: command };
      const restored = restoreReplyDraft(serializeReplyDraft(draft), snapshotReplyDraft(draft));
      expect(restored.quotes[0]?.id).not.toBe("posted-item");
      expect(zofCommandTarget(restored.text, restored.quotes, repo, false)).toEqual({
        itemId: "posted-item",
        repository: repo,
      });
    },
  );
  it("accepts a selection added after typing the command and refuses mixed instructions", () => {
    const draft = appendReplyQuote({ text: command }, "change", "posted-item");
    expect(zofCommandTarget(draft.text, draft.quotes, repo, false)).toEqual({
      itemId: "posted-item",
      repository: repo,
    });
    expect(zofCommandTarget("hello", draft.quotes, repo, false)).toHaveProperty("error");
  });
});

describe("item-scoped check requests", () => {
  it("submits once with no body and caches the receipt for both entry points", async () => {
    const client = new QueryClient();
    const receipt = { status: "running", source_item_id: "post", repo };
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValue(Response.json(receipt));
    await Promise.all([
      startZofCheck(client, "session/1", "post", repo),
      startZofCheck(client, "session/1", "post", repo),
    ]);
    expect(await startZofCheck(client, "session/1", "post", repo)).toEqual(receipt);
    expect(fetch).toHaveBeenCalledExactlyOnceWith("/v1/sessions/session%2F1/items/post/zof-check", {
      method: "POST",
      signal: undefined,
    });
    expect(client.getQueryData(zofCheckKey("session/1", "post", repo))).toEqual(receipt);
    client.clear();
  });
  it("confirms a completed repeated start through the authenticated receipt read", async () => {
    const client = new QueryClient();
    const check = { status: "failed", source_item_id: "post", repo, result_item_id: "result" };
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(Response.json({ ...check, status: "passed" }))
      .mockResolvedValueOnce(Response.json(check));
    expect(await startZofCheck(client, "s", "post", repo)).toEqual(check);
    expect(fetch.mock.calls.map(([, options]) => options?.method)).toEqual(["POST", "GET"]);
    client.clear();
  });
  it("a missing run is an empty read; a permission error is surfaced", async () => {
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValueOnce(new Response(null, { status: 404 }))
      .mockResolvedValueOnce(Response.json({ detail: "Permission denied" }, { status: 403 }));
    expect(await getZofCheck("s", "p", repo)).toBeNull();
    expect(fetch).toHaveBeenCalledWith("/v1/sessions/s/items/p/zof-check", {
      method: "GET",
      signal: undefined,
    });
    await expect(getZofCheck("s", "p", repo)).rejects.toThrow("Permission denied");
  });
});
