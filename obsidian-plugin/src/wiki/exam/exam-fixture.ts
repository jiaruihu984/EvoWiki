/**
 * 真题 as the fakes serve it (fake.ts, the demo fixture): a page's questions with their keys, and the server's rules
 * (exam_view.py). A graded question's answer, explanation and correct options are withheld until it is answered; an
 * answer is graded against `correct` ([-1] = 不知道), once a day. The demo's questions are app.js EXAM's.
 */
import { ApiError } from "../../api/errors";
import type { ExamItemOut, ExamSelfIn, ExamSelfOut, PageExamOut } from "../schema";

const http = (status: number, detail: string): ApiError => new ApiError(status, detail);

/** One page's 真题 with every key (`correct` set on graded items), and today's picks. */
export class ExamStore {
  private readonly picks = new Map<string, number[]>();
  constructor(private readonly full: PageExamOut) {}

  /** What GET /wiki/pages/{id}/exam answers: keys only on answered graded items. */
  view(): PageExamOut {
    const items = this.full.items.map((it): ExamItemOut => {
      if (!it.graded) return { ...it };
      const picked = this.picks.get(it.item_id) ?? null;
      return picked === null
        ? { ...it, answer: null, explanation: null, correct: null, answered: null, answer_ref: null }
        : { ...it, answered: picked, done: true };
    });
    return { ...this.full, items };
  }

  answer(itemId: string, choice: number[]): ExamSelfOut {
    const it = this.full.items.find((x) => x.item_id === itemId);
    if (it === undefined) throw http(404, "没有这道题");
    if (!it.graded) throw http(422, "这道题不可在页面上作答");
    const idk = choice.length === 1 && choice[0] === -1;
    const picked = [...new Set(choice)].sort((a, b) => a - b);
    if (choice.length === 0 || (!idk && (picked.length !== choice.length || picked.some((i) => i < 0 || i >= it.options.length)
      || (it.kind !== "multi" && picked.length !== 1)))) throw http(422, "选项不对");
    if (this.picks.has(itemId) || it.done) return { status: "duplicate" };
    this.picks.set(itemId, idk ? [-1] : picked);
    return { status: it.answer_ref != null ? "k" : "score" };
  }

  self(itemId: string, result: ExamSelfIn["result"]): ExamSelfOut {
    const it = this.full.items.find((x) => x.item_id === itemId);
    if (it === undefined) throw http(404, "没有这道题");
    if (result !== "done" && !it.has_key) throw http(422, "这道题没有答案，仅可标记为已完成");
    if (it.done) return { status: "duplicate" };
    it.done = true;
    return { status: result === "done" ? "done" : "score" };
  }
}

const graded = (o: Partial<ExamItemOut> & Pick<ExamItemOut, "item_id" | "stem" | "options" | "kind" | "correct">): ExamItemOut => ({
  number: null, context: null, has_key: true, graded: true, answer: null, explanation: null, source_title: "", page: null,
  printed_page: null, done: false, answered: null, answer_ref: null, section_id: "s3", item_version: null, ...o,
});

/** app.js EXAM: two graded questions, then 第 7 题 (an answer, the 大题 passage) and 第 12 题 (no answer). */
export function demoPageExam(): PageExamOut {
  return {
    sources: ["线性代数期末试卷 2023", "考研数学一真题"], frequent: true,
    items: [
      graded({ item_id: "e3", number: "3", stem: "设 A = [[2, 1], [0, 3]]，A 的特征值是", options: ["1 和 3", "2 和 3", "2 和 1", "0 和 5"],
        kind: "single", correct: [1], answer: "B", explanation: "上三角矩阵的特征值就是对角线上的数。",
        source_title: "线性代数期末试卷 2023", page: 2, printed_page: "2", answer_ref: "exam:e3:demo" }),
      graded({ item_id: "e5", number: "5", stem: "若 A v = λ v 且 v ≠ 0，则 v 的任意非零倍数也是 A 属于 λ 的特征向量。", options: ["对", "错"],
        kind: "tf", correct: [0], answer: "对", explanation: "A(cv) = c·Av = λ(cv)。",
        source_title: "考研数学一真题", page: 9, printed_page: "7", answer_ref: "exam:e5:demo" }),
      { item_id: "e7", number: "7", context: "已知矩阵 A = [[4, 1], [2, 3]]。", stem: "（2）求 A 的全部特征值和特征向量。", options: [], kind: "open",
        has_key: true, graded: false, answer: "λ₁ = 2，特征向量 k[1, −2]；λ₂ = 5，特征向量 k[1, 1]（k ≠ 0）。",
        explanation: "|A − λE| = (4 − λ)(3 − λ) − 2 = (λ − 2)(λ − 5)，令它等于 0。", source_title: "线性代数期末试卷 2023",
        page: 3, printed_page: "3", done: false, answered: null, correct: null, answer_ref: null, section_id: null, item_version: null },
      { item_id: "e12", number: "12", context: null, stem: "证明：n 阶矩阵 A 可逆，当且仅当 0 不是 A 的特征值。", options: [], kind: "open",
        has_key: false, graded: false, answer: null, explanation: null, source_title: "考研数学一真题", page: 14, printed_page: "12", done: false, answered: null, correct: null, answer_ref: null, section_id: null, item_version: null },
    ],
  };
}
