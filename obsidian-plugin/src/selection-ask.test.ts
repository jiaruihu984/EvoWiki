import { describe, expect, it } from "vitest";
import { headingAt, readingSelection } from "./selection-ask";

const h = (heading: string, line: number) => ({ heading, position: { start: { line } } });

describe("headingAt", () => {
  it("returns null with no headings or none at/above the line", () => {
    expect(headingAt(undefined, 5)).toBeNull();
    expect(headingAt([], 5)).toBeNull();
    expect(headingAt([h("Later", 6)], 5)).toBeNull();
  });

  it("includes a heading on the selection's own line (<=)", () => {
    expect(headingAt([h("Here", 5)], 5)).toBe("Here");
  });

  it("the last heading at or above the line wins", () => {
    const hs = [h("Intro", 0), h("Method", 3), h("Results", 8)];
    expect(headingAt(hs, 7)).toBe("Method");
    expect(headingAt(hs, 8)).toBe("Results");
    expect(headingAt(hs, 2)).toBe("Intro");
  });

  it("a blank nearest heading gives null (never \"\") and does not fall back to an earlier one", () => {
    expect(headingAt([h("Intro", 0), h("   ", 3)], 4)).toBeNull();
    expect(headingAt([h("", 1)], 1)).toBeNull();
  });
});

describe("readingSelection", () => {
  const note = (html: string): HTMLElement => { const d = document.importNode(new DOMParser().parseFromString(`<div>${html}</div>`, "text/html").body.firstElementChild as HTMLElement, true); document.body.append(d); return d; };
  const select = (n: Node, from: number, to: number): void => { document.getSelection()!.setBaseAndExtent(n, from, n, to); };

  it("the words selected in the reading view, under the nearest heading above them", () => {
    const d = note('<h2 data-heading="Intro">Intro</h2><p>one</p><h2 data-heading="Method">Method ⋯</h2><p id="x">two three</p><h2 data-heading="Later">Later</h2>');
    select(d.querySelector("#x")!.firstChild!, 0, 3);
    expect(readingSelection(d, document.getSelection())).toEqual({ text: "two", heading: "Method" });
    d.remove();
  });

  it("a selection elsewhere (the sidebar) is not the note's; a collapsed one is empty", () => {
    const d = note("<p>one</p>"), other = note("<p>chat</p>");
    select(other.querySelector("p")!.firstChild!, 0, 4);
    expect(readingSelection(d, document.getSelection())).toBeNull();
    select(d.querySelector("p")!.firstChild!, 1, 1);
    expect(readingSelection(d, document.getSelection())).toEqual({ text: "", heading: null });
    d.remove(); other.remove();
  });
});
