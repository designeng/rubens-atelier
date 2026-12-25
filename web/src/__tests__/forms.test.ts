import { describe, expect, it } from "vitest";
import { fieldErrors } from "../api/client";
import { repoFromInput, stateLabel } from "../format";
import duty from "../../../workflows/duty.yaml?raw";
import deals from "../../../workflows/daily_deals.yaml?raw";
import story from "../../../workflows/story.yaml?raw";

describe("fieldErrors", () => {
  it("says what to correct instead of the server's pattern", () => {
    const got = fieldErrors([
      { loc: ["body", "slug"], type: "string_pattern_mismatch", msg: "String should match pattern '...'" },
      { loc: ["body", "budget_usd"], type: "greater_than", msg: "x", ctx: { gt: 0 } },
    ]);
    expect(got).toEqual({
      slug: "Short name: use lowercase letters, digits and dashes, like my-shop.",
      budget_usd: "Budget: must be more than 0.",
    });
  });
});

describe("repoFromInput", () => {
  it("takes owner/name out of a pasted GitHub address", () => {
    for (const text of ["https://github.com/acme/shop", "github.com/acme/shop.git", "git@github.com:acme/shop.git", "https://github.com/acme/shop/pull/4"])
      expect(repoFromInput(text)).toBe("acme/shop");
  });
  it("leaves anything else as typed", () => {
    expect(repoFromInput(" acme/shop ")).toBe("acme/shop");
    expect(repoFromInput("https://gitlab.com/acme/shop")).toBe("https://gitlab.com/acme/shop");
  });
});

describe("stateLabel", () => {
  it("names every state and action of the shipped workflows", () => {
    const names = [story, duty, deals].flatMap((yaml) => [
      ...[...yaml.split("\nstates:\n")[1].matchAll(/^ {2}(\w+):/gm)].map((m) => m[1]),
      ...[...yaml.matchAll(/^ {4}(?:action|check): (\w+)/gm)].map((m) => m[1]),
    ]);
    expect(names.length).toBeGreaterThan(20);
    expect(names.filter((n) => stateLabel(n) === n)).toEqual([]);
  });

  it("leaves a custom workflow's names as they are", () => {
    expect(["triage", "constructor"].map(stateLabel)).toEqual(["triage", "constructor"]);
  });
});
