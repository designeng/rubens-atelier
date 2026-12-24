import { describe, expect, it } from "vitest";
import { fieldErrors } from "../api/client";
import { repoFromInput } from "../format";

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
