import { reviewRequest } from "../../api";

interface Card {
  instance_id: string;
  round_id: string;
  front: string;
  answer: string;
  cloze: boolean;
}

interface DueResponse {
  cards: Card[];
  total: number;
}

interface ReviewResponse {
  applied: boolean;
  state: { schedule: { due_at: number } | null } | null;
}

type Rating = "again" | "hard" | "good";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "操作未完成，请重试。";
}

Page({
  data: {
    card: null as Card | null,
    total: 0,
    revealed: false,
    busy: false,
    loaded: false,
    showPair: false,
    code: "",
    feedback: "",
    error: "",
    retry: "" as Rating | "",
  },

  onShow() {
    void this.refresh();
  },

  async onPullDownRefresh() {
    try {
      await this.refresh();
    } finally {
      wx.stopPullDownRefresh();
    }
  },

  async loadQueue() {
    const result = await reviewRequest<DueResponse>("/v1/due");
    this.setData({
      card: result.cards[0] || null,
      total: result.total,
      revealed: false,
      loaded: true,
      retry: "",
    });
  },

  async refresh() {
    if (this.data.busy) return;
    this.setData({ busy: true, error: "" });
    try {
      await this.loadQueue();
    } catch (error) {
      this.setData({ error: errorMessage(error) });
    } finally {
      this.setData({ busy: false });
    }
  },

  reveal() {
    this.setData({ revealed: true });
  },

  async rate(event: WechatMiniprogram.TouchEvent) {
    const { card, revealed, busy, retry } = this.data;
    const rating = event.currentTarget.dataset.rating as Rating;
    if (!card || !revealed || busy || (retry && retry !== rating)) return;
    this.setData({ busy: true, error: "", feedback: "", retry: rating });
    try {
      const result = await reviewRequest<ReviewResponse>("/v1/reviews", "POST", {
        instance_id: card.instance_id,
        round_id: card.round_id,
        rating,
      });
      const nextDue = result.state?.schedule?.due_at;
      const next = nextDue ? new Date(nextDue * 1000).toLocaleString("zh-CN") : "";
      this.setData({
        card: null,
        revealed: false,
        loaded: false,
        retry: "",
        feedback: result.applied ? (next ? "下次复习 " + next : "复习已记录。") : "这张卡已在另一端更新。",
      });
      await this.loadQueue();
    } catch (error) {
      this.setData({ error: errorMessage(error) });
    } finally {
      this.setData({ busy: false });
    }
  },

  togglePair() {
    this.setData({ showPair: !this.data.showPair });
  },

  inputCode(event: WechatMiniprogram.Input) {
    this.setData({ code: event.detail.value.trim() });
  },

  async pair() {
    if (this.data.busy || !/^[0-9a-fA-F]{12}$/.test(this.data.code)) return;
    this.setData({ busy: true, error: "", feedback: "" });
    try {
      await reviewRequest("/v1/pairs/claim", "POST", { code: this.data.code });
      this.setData({ code: "", showPair: false, feedback: "配对已确认，请在电脑上点击「完成绑定」。" });
    } catch (error) {
      this.setData({ error: errorMessage(error) });
    } finally {
      this.setData({ busy: false });
    }
  },

  async revoke() {
    const { confirm } = await wx.showModal({
      title: "暂停电脑同步",
      content: "已同步的词卡仍可复习。原电脑需要重新配对才能继续同步。",
      confirmText: "暂停同步",
    });
    if (!confirm || this.data.busy) return;
    this.setData({ busy: true, error: "", feedback: "" });
    try {
      await reviewRequest("/v1/desktop", "DELETE");
      this.setData({ feedback: "已暂停电脑同步。", showPair: false });
    } catch (error) {
      this.setData({ error: errorMessage(error) });
    } finally {
      this.setData({ busy: false });
    }
  },
});
