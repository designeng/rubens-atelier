import { describe, expect, it } from "vitest";
import { changedFields, createDrafts, draftKey, DRAFT_TTL_MS } from "../drafts";

function memory(entries: Record<string, string> = {}) {
  const map = new Map(Object.entries(entries));
  return {
    map,
    get length() {
      return map.size;
    },
    key: (i: number) => [...map.keys()][i] ?? null,
    getItem: (k: string) => map.get(k) ?? null,
    setItem: (k: string, v: string) => void map.set(k, v),
    removeItem: (k: string) => void map.delete(k),
  };
}

describe("drafts", () => {
  it("survive a reload and go once sent", () => {
    const store = memory();
    createDrafts(store).set("a", { title: "Half a story" });
    const later = createDrafts(store);
    expect(later.get("a")).toEqual({ title: "Half a story" });
    later.clear("a");
    expect(later.has("a")).toBe(false);
    expect(createDrafts(store).has("a")).toBe(false);
  });

  it("are forgotten when emptied", () => {
    const store = memory();
    const d = createDrafts(store);
    d.set("a", "text");
    d.set("a", "");
    expect(store.map.size).toBe(0);
    expect(d.text("a")).toBe("");
  });

  it("drop old and broken entries and leave the rest of the storage alone", () => {
    const store = memory({
      token: "secret",
      "draft:old": JSON.stringify({ at: 0, value: "x" }),
      "draft:older": JSON.stringify({ at: 1, value: "x" }),
      "draft:broken": "{",
      "draft:new": JSON.stringify({ at: DRAFT_TTL_MS, value: "y" }),
    });
    const d = createDrafts(store, () => DRAFT_TTL_MS + 1);
    expect(d.text("new")).toBe("y");
    expect([...store.map.keys()]).toEqual(["token", "draft:new"]);
  });

  it("work for the page's life without storage", () => {
    const full = { ...memory(), setItem: () => { throw new Error("quota"); } };
    for (const d of [createDrafts(null), createDrafts(full)]) {
      d.set("a", "text");
      expect(d.text("a")).toBe("text");
    }
  });

  it("follow another tab", () => {
    const d = createDrafts(memory());
    d.set("a", "text");
    d.sync("draft:a", null);
    expect(d.has("a")).toBe(false);
    d.sync("draft:a", JSON.stringify({ at: Date.now(), value: "theirs" }));
    expect(d.text("a")).toBe("theirs");
    d.sync("theme", "day");
    expect(d.text("a")).toBe("theirs");
  });

  it("are apart for each project, story and request", () => {
    const keys = [
      draftKey.decision("p", "i", "1"), draftKey.decision("p", "i", "2"), draftKey.decision("q", "i", "1"),
      draftKey.comment("p", "i"), draftKey.editItem("p", "i"), draftKey.note("p"), draftKey.note("p", "i"),
    ];
    expect(new Set(keys).size).toBe(keys.length);
  });
});

describe("changedFields", () => {
  it("names only what differs", () => {
    const base = { title: "A", body: "", blocked_by: ["x"] };
    expect(changedFields({ ...base, blocked_by: ["x"] }, base)).toBeNull();
    expect(changedFields({ ...base, body: "more" }, base)).toEqual({ body: "more" });
  });
});
