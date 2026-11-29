"""Plot paired first-to-second pass reversals in the registered five-format study."""
import argparse
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
from matplotlib.patches import Patch
from matplotlib.ticker import FuncFormatter, MultipleLocator


ARMS = ("fact", "episode", "procedure", "lesson", "free", "select")
LABELS = ("사실", "경험 경과", "절차", "교훈", "자유", "자유형 선택 조회")
DOMAINS = {"retail": "리테일", "airline": "항공"}
LOSS, GAIN = "#ae523d", "#176978"


def main(source, output):
    summary = json.loads(source.read_text())
    if not summary["complete"]:
        raise ValueError("Use the sealed two-benchmark summary to publish the figure")
    korean = Path("/mnt/c/Windows/Fonts/malgun.ttf")
    if korean.is_file():
        font_manager.fontManager.addfont(str(korean))
    installed = {font.name for font in font_manager.fontManager.ttflist}
    families = ("Malgun Gothic", "Noto Sans CJK KR", "AppleGothic", "WenQuanYi Zen Hei")
    preferred = next((family for family in families if family in installed), "sans-serif")
    plt.rcParams.update({"font.family": preferred, "axes.unicode_minus": False, "text.color": "#202b31"})
    fig, axes = plt.subplots(1, 2, figsize=(11.3, 5.4), sharex=True)
    maximum = 0
    for ax, (domain, label) in zip(axes, DOMAINS.items()):
        bench = summary["benchmarks"][domain]
        for y, arm in enumerate(ARMS):
            group = bench["arms"][arm]
            counts = group["transition_counts"]
            graded = group["success"]["yes"] + group["success"]["no"]
            if not graded:
                raise ValueError("An arm has no scored tasks")
            for direction, state, color in ((-1, "success_to_failure", LOSS), (1, "failure_to_success", GAIN)):
                n = counts.get(state, 0)
                end = direction * n * 100 / graded
                maximum = max(maximum, abs(end))
                ax.barh(y, end, height=.53, color=color, zorder=3)
                ax.annotate(f"{n}/{graded}", (end, y), xytext=(direction*4, 0), textcoords="offset points",
                            va="center", ha="right" if direction == -1 else "left", fontsize=9, color=color)
        ax.set(title=f"{label}   {bench['registered_tasks']}과제", yticks=range(len(LABELS)), yticklabels=LABELS)
        ax.set_ylim(len(LABELS)-.35, -.65)
        ax.title.set_size(14)
        ax.title.set_y(1.015)
        ax.axvline(0, color="#62707a", lw=1)
        ax.grid(axis="x", color="#e0e5e7", lw=.7, zorder=0)
        ax.spines[:].set_visible(False)
        ax.tick_params(axis="both", length=0, labelsize=10)
        ax.xaxis.set_major_formatter(FuncFormatter(lambda x, _: f"{abs(x):.0f}%"))
    limit = max(15, math.ceil((maximum+6)/5)*5)
    for ax in axes:
        ax.set_xlim(-limit,limit)
        ax.xaxis.set_major_locator(MultipleLocator(5 if limit<=25 else 10))
    fig.subplots_adjust(left=.126, right=.97, bottom=.19, top=.77, wspace=.5)
    fig.text(.055,.94,"무기억 1회차에서 후속 상담으로 성패가 바뀐 과제",fontsize=18,weight="bold")
    fig.legend(handles=[Patch(color=LOSS,label="성공 → 실패"),Patch(color=GAIN,label="실패 → 성공")],
               loc="upper left",bbox_to_anchor=(.05,.90),ncol=2,frameon=False,fontsize=11)
    fig.text(.055,.065,"분모는 무기억과 해당 정책이 모두 공식 채점된 과제 수입니다. 각 과제의 최초 등록 조건과 세 차례 이내의 시도를 사용했습니다.",
             fontsize=10,color="#3e5059")
    fig.savefig(output,dpi=180,facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    main(args.summary, args.output)
