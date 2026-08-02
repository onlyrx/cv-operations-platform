import { Check, Copy, FishSymbol } from "lucide-react";
import { useEffect, useState } from "react";

export function AuthorCredit() {
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 1800);
    return () => window.clearTimeout(timer);
  }, [copied]);

  const copyAccountName = async () => {
    try {
      await navigator.clipboard.writeText("故海鱼光");
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };

  return (
    <button
      type="button"
      className={`author-credit${copied ? " is-copied" : ""}`}
      onClick={() => void copyAccountName()}
      title="复制公众号名称"
      aria-label="作者公众号：故海鱼光，点击复制公众号名称"
    >
      <span className="author-credit-mark" aria-hidden="true">
        <FishSymbol size={15} strokeWidth={1.8} />
      </span>
      <span className="author-credit-copy" aria-live="polite">
        <span>{copied ? "已复制公众号" : "作者公众号"}</span>
        <strong>{copied ? "故海鱼光" : "@故海鱼光"}</strong>
      </span>
      <span className="author-credit-action" aria-hidden="true">
        {copied ? <Check size={13} /> : <Copy size={13} />}
      </span>
    </button>
  );
}
