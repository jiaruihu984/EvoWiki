import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/errors";
import type { WikiHttp, WikiHttpRequest } from "./api";
import {
  MemoryFilesClient,
  MemoryLimitExceededError,
  MemoryVersionConflictError,
  type MemoryFileOut,
  type MemoryFilesOut,
  type MemoryMergeDiff,
  type MemoryMigrationPreviewOut,
} from "./memory-files";

type WikiReply = Awaited<ReturnType<WikiHttp["request"]>>;

const FILE: MemoryFileOut = {
  slug: "MEMORY",
  kind: "index",
  title: "MEMORY.md",
  version: 2,
  sha256: "sha-2",
  updated_by: "user",
  updated_at: "2026-12-22T08:00:00Z",
  content: "# Memory\n",
};

const FILES_OUT: MemoryFilesOut = {
  migrated: false,
  autodream: {
    last_run_at: null,
    watermark_seq: 0,
    watermark_at: null,
    watermark_session_id: "",
    last_status: "idle",
    running: false,
  },
  files: [FILE],
};

function makeClient(reply: (req: WikiHttpRequest) => WikiReply) {
  const reqs: WikiHttpRequest[] = [];
  const http: WikiHttp = {
    request: vi.fn((req: WikiHttpRequest) => {
      reqs.push(req);
      return Promise.resolve(reply(req));
    }),
  };
  const client = new MemoryFilesClient(() => ({ baseUrl: "http://127.0.0.1:8000", userId: "robin" }), http);
  return { client, reqs };
}

describe("MemoryFilesClient", () => {
  it("listFiles sends query params and user header", async () => {
    const { client, reqs } = makeClient(() => ({ status: 200, text: JSON.stringify(FILES_OUT) }));
    const out = await client.listFiles({ includeContent: true, kind: "topic", slug: "math" });
    expect(out).toEqual(FILES_OUT);
    expect(reqs[0]).toMatchObject({
      method: "GET",
      url: "http://127.0.0.1:8000/assistant/memory/files?include_content=true&kind=topic&slug=math",
      headers: { "X-EvoWiki-User": "robin" },
    });
  });

  it("getFile encodes slug and parses MemoryFileOut", async () => {
    const { client, reqs } = makeClient(() => ({ status: 200, text: JSON.stringify(FILE) }));
    const out = await client.getFile("linear-algebra");
    expect(out).toEqual(FILE);
    expect(reqs[0]?.url).toBe("http://127.0.0.1:8000/assistant/memory/files/linear-algebra");
  });

  it("putFile sends expected_version, title, force and returns saved file", async () => {
    const { client, reqs } = makeClient(() => ({ status: 200, text: JSON.stringify({ ...FILE, version: 3 }) }));
    const out = await client.putFile("MEMORY", { content: "# Updated\n", expected_version: 2, title: "MEMORY.md", force: true });
    expect(out.version).toBe(3);
    expect(reqs[0]?.method).toBe("PUT");
    expect(JSON.parse(reqs[0]!.body as string)).toEqual({
      content: "# Updated\n",
      expected_version: 2,
      title: "MEMORY.md",
      force: true,
    });
  });

  it.each(["top-level", "fastapi-detail"] as const)("putFile throws MemoryVersionConflictError on 409 (%s)", async (shape) => {
    const inner = { code: "version_conflict", detail: "stale version", current: FILE };
    const body = shape === "top-level" ? inner : { detail: inner };
    const { client } = makeClient(() => ({ status: 409, text: JSON.stringify(body) }));
    await expect(client.putFile("MEMORY", { content: "x", expected_version: 1 })).rejects.toSatisfy((err: unknown) => {
      expect(err).toBeInstanceOf(MemoryVersionConflictError);
      const conflict = err as MemoryVersionConflictError;
      expect(conflict.status).toBe(409);
      expect(conflict.code).toBe("version_conflict");
      expect(conflict.detail).toBe("stale version");
      expect(conflict.current).toEqual(FILE);
      return true;
    });
  });

  it("putFile throws MemoryLimitExceededError with mergeDiff on 409 memory_limit_exceeded", async () => {
    const mergeDiff: MemoryMergeDiff = {
      proposed_content: "# Compacted\n",
      diff: "- old\n+ compacted",
      current_lines: 220,
      max_lines: 200,
      pinned_entries: 45,
      max_pinned_entries: 40,
      pinned_tokens: 1800,
      max_pinned_tokens: 1600,
    };
    const { client } = makeClient(() => ({
      status: 409,
      text: JSON.stringify({ detail: { code: "memory_limit_exceeded", detail: "Too many lines", reason: "max_lines", merge_diff: mergeDiff } }),
    }));
    await expect(client.putFile("MEMORY", { content: "x", expected_version: 0 })).rejects.toSatisfy((err: unknown) => {
      expect(err).toBeInstanceOf(MemoryLimitExceededError);
      const lim = err as MemoryLimitExceededError;
      expect(lim.status).toBe(409);
      expect(lim.reason).toBe("max_lines");
      expect(lim.mergeDiff).toEqual(mergeDiff);
      return true;
    });
  });

  it("getMigration passes vault_id when supplied and executeMigration returns 409 conflict payload instead of throwing", async () => {
    const preview: MemoryMigrationPreviewOut = {
      user_id: "robin", vault_id: "v1", migrated: false, migration_status: "pending", has_legacy_data: true, uses_autodream: false,
      source_version: "1", target_baseline_sha: "base", mapped_pinned_lines: ["- a"], unknown_sections: [],
      skipped_derived_sections: [], conflicts: [], candidate_content: "", candidate_sha256: "c1", parity_ok: true,
    };
    const conflictResult = {
      status: "conflict", user_id: "robin", vault_id: "v1", migrated: false, memory_sha256: "sha", conflicts: ["baseline_mismatch"], unknown_sections: [],
    };
    const { client, reqs } = makeClient((req) => {
      if (req.method === "GET") return { status: 200, text: JSON.stringify(preview) };
      return { status: 409, text: JSON.stringify(conflictResult) };
    });
    expect(await client.getMigration("v1")).toEqual(preview);
    expect(reqs[0]?.url).toBe("http://127.0.0.1:8000/assistant/memory/migration?vault_id=v1");

    const res = await client.executeMigration({ vault_id: "v1", legacy_markdown: "## 我是谁\n程序员", expected_baseline_sha: "base", mode: "migrate" });
    expect(res).toEqual(conflictResult);
    expect(JSON.parse(reqs[1]!.body as string)).toEqual({
      vault_id: "v1", legacy_markdown: "## 我是谁\n程序员", expected_baseline_sha: "base", mode: "migrate",
    });
  });

  it("passes on an HTTP error as ApiError", async () => {
    const { client } = makeClient(() => ({ status: 404, text: JSON.stringify({ detail: "not found" }) }));
    await expect(client.getFile("missing")).rejects.toBeInstanceOf(ApiError);
  });
});
