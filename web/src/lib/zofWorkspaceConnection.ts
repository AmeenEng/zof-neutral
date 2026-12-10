import { authenticatedFetch } from "./identity";

export type WorkspaceStatus =
  | { kind: "disabled" | "disconnected" }
  | { kind: "connected"; userId: string; companyId: string; companyName?: string };

export interface WorkspaceApproval {
  userCode: string;
  verificationUri: string;
  expiresAt: number;
  interval: number;
}

const invalid = () => new Error("Zof workspace status unavailable.");

export class ZofConnectionConflict extends Error {}

async function request(action: "status" | "connect" | "poll" | "disconnect", signal: AbortSignal) {
  const write = action !== "status";
  const response = await authenticatedFetch(`/v1/connections/zof/${action}`, {
    method: write ? "POST" : "GET",
    ...(write && { headers: { "Content-Type": "application/json" }, body: "{}" }),
    cache: "no-store",
    signal,
  });
  if (action === "connect" && response.status === 409) throw new ZofConnectionConflict();
  if (!response.ok) throw invalid();
  return response.json();
}

export async function zofWorkspaceStatus(signal: AbortSignal): Promise<WorkspaceStatus> {
  const data = await request("status", signal);
  if (data?.enabled === false) return { kind: "disabled" };
  if (data?.enabled !== true) throw invalid();
  if (data.connected === false) return { kind: "disconnected" };
  const account = data.account;
  if (
    data.connected !== true ||
    typeof account?.userId !== "string" ||
    !account.userId ||
    typeof account.companyId !== "string" ||
    !account.companyId
  )
    throw invalid();
  return {
    kind: "connected",
    userId: account.userId,
    companyId: account.companyId,
    companyName: typeof account.companyName === "string" ? account.companyName : undefined,
  };
}

export async function startZofWorkspaceApproval(signal: AbortSignal): Promise<WorkspaceApproval> {
  const data = await request("connect", signal);
  if (
    typeof data?.userCode !== "string" ||
    !/^[A-Z0-9]{4}-[A-Z0-9]{4}$/.test(data.userCode) ||
    typeof data.verificationUri !== "string" ||
    !Number.isSafeInteger(data.expiresIn) ||
    data.expiresIn <= 0 ||
    data.expiresIn > 3600 ||
    !Number.isSafeInteger(data.interval) ||
    data.interval <= 0 ||
    data.interval > data.expiresIn
  )
    throw invalid();
  // Neutral validates the origin against its configured Console. Keep the user on a web URL.
  const uri = new URL(data.verificationUri);
  const local = uri.protocol === "http:" && ["127.0.0.1", "[::1]"].includes(uri.hostname);
  if (
    (uri.protocol !== "https:" && !local) ||
    uri.username ||
    uri.password ||
    uri.pathname !== "/device" ||
    uri.search ||
    uri.hash
  )
    throw invalid();
  return {
    userCode: data.userCode,
    verificationUri: uri.href,
    expiresAt: Date.now() + data.expiresIn * 1000,
    interval: data.interval * 1000,
  };
}

export async function pollZofWorkspaceApproval(signal: AbortSignal) {
  const data = await request("poll", signal);
  switch (data?.status) {
    case "pending":
    case "slow_down":
    case "connected":
    case "denied":
    case "expired":
      return data.status as "pending" | "slow_down" | "connected" | "denied" | "expired";
    default:
      throw invalid();
  }
}

export async function disconnectZofWorkspace(signal: AbortSignal) {
  if ((await request("disconnect", signal))?.connected !== false) throw invalid();
}
