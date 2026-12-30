const versionTabs = [
  ["history", "历史版本"],
  ["changes", "最近变更"],
  ["compare", "版本对比"],
  ["storage", "存储与备份"],
] as const;
export function VersionTabs({tab, chooseTab}: {tab: string; chooseTab: (value: string) => void}) {
  return (
    <div role="tablist" className="version-tabs version-main-tabs" aria-label="版本管理分类"
        onKeyDown={(event) => {
          const direction = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
          if (!direction && event.key !== "Home" && event.key !== "End") return;
          const items = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]'));
          const currentIndex = items.indexOf(document.activeElement as HTMLButtonElement);
          const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
            : (currentIndex + direction + items.length) % items.length;
          event.preventDefault();
          items[next]?.focus();
          items[next]?.click();
        }}>
        {versionTabs.map(([value, label]) => (
          <button
            type="button"
            key={value}
            role="tab"
            id={`version-tab-${value}`}
            aria-selected={tab === value}
            aria-controls="version-panel"
            autoFocus={tab === value && history.state?.vksVersionTabFocus === value}
            tabIndex={tab === value ? 0 : -1}
            onClick={() => chooseTab(value)}
          >
            {label}
          </button>
        ))}
      </div>
  );
}
