"use client"

import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts"
import { HoldingsTable } from "@/components/holdings-table"
import { OperatingCostsCard } from "@/components/operating-costs-card"
import { useLanguage } from "@/components/language-provider"
import { formatCurrency } from "@/lib/currency"
import type { DashboardData, Holding, Market, Season3Block, TradeStats } from "@/types/dashboard"

// Season 3 public layout: the real account on its valuation basis, the simulator as a separate,
// labelled virtual record. No target prices and no summed per-trade returns.

const AXIS_TICK = { fill: "var(--muted-foreground)", fontSize: 11, fontFamily: "var(--font-geist-mono), ui-monospace, monospace" }
const signed = (v: number | null | undefined, digits = 2) =>
  v == null ? "—" : `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(digits)}%`
const toneClass = (v: number | null | undefined) =>
  v == null || v === 0 ? "text-foreground" : v > 0 ? "text-success" : "text-destructive"

function useKo() {
  const { language } = useLanguage()
  return language === "ko"
}

export function Season3Notice({ kind }: { kind: "account" | "simulator" }) {
  const ko = useKo()
  const lines = kind === "account"
    ? ko
      ? ["대표 계좌의 운용 기록을 공개하는 것이며, 특정 종목의 매수·매도 권유가 아닙니다.",
         "과거 수익률은 미래 수익을 보장하지 않으며, 원금 손실이 발생할 수 있습니다.",
         "운영자는 금융투자업자가 아니며, 개별 투자 상담을 제공하지 않습니다."]
      : ["This discloses the operating record of the primary account and is not a recommendation to buy or sell any security.",
         "Past returns do not guarantee future results; you can lose principal.",
         "The operator is not a licensed investment firm and gives no individual advice."]
    : ko
      ? ["프리즘 시뮬레이터는 정해진 칸 단위로 자금을 나눈 가상 운용 기록이며, 실계좌와 금액·체결이 다를 수 있습니다.",
         "과거 수익률은 미래 수익을 보장하지 않으며, 원금 손실이 발생할 수 있습니다.",
         "특정 종목의 매수·매도 권유가 아니며, 운영자는 금융투자업자가 아니고 개별 투자 상담을 제공하지 않습니다."]
      : ["The PRISM simulator is a virtual record that splits capital into fixed slots; amounts and fills can differ from the real account.",
         "Past returns do not guarantee future results; you can lose principal.",
         "Not a recommendation to buy or sell any security; the operator is not a licensed investment firm and gives no individual advice."]
  return (
    <div className="rounded-md border border-border px-4 py-3 text-xs text-muted-foreground space-y-1">
      <p className="font-medium text-foreground">{ko ? "유의사항" : "Notice"}</p>
      <ul className="list-disc pl-4 space-y-0.5">
        {lines.map((line) => <li key={line}>{line}</li>)}
      </ul>
    </div>
  )
}

export function TradeStatsCard({ stats, title, note }: { stats: TradeStats; title: string; note?: string }) {
  const ko = useKo()
  const cell = (label: string, value: string, cls = "text-foreground", sub?: string) => (
    <div className="min-w-0">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className={`mt-1 font-mono tabular-nums text-lg ${cls}`}>{value}</dd>
      {sub && <dd className="text-[11px] text-muted-foreground">{sub}</dd>}
    </div>
  )
  return (
    <Card className="gap-0 py-0 rounded-lg shadow-none">
      <CardHeader className="px-5 pt-4 pb-3">
        <CardTitle className="text-sm font-medium">{title}</CardTitle>
      </CardHeader>
      <CardContent className="px-5 pb-4 space-y-3">
        {stats.count === 0 ? (
          <p className="text-sm text-muted-foreground">{ko ? "아직 청산한 매매가 없습니다." : "No closed trades yet."}</p>
        ) : (
          <dl className="grid grid-cols-2 sm:grid-cols-5 gap-4">
            {cell(ko ? "청산 매매" : "Closed trades", `${stats.count}${ko ? "건" : ""}`)}
            {cell(ko ? "승률" : "Win rate", stats.win_rate == null ? "—" : `${stats.win_rate.toFixed(1)}%`, "text-foreground",
              ko ? `${stats.wins}승 ${stats.losses}패` : `${stats.wins}W ${stats.losses}L`)}
            {cell(ko ? "평균 수익" : "Average win", signed(stats.avg_win), toneClass(stats.avg_win), ko ? "이긴 매매" : "winning trades")}
            {cell(ko ? "평균 손실" : "Average loss", signed(stats.avg_loss), toneClass(stats.avg_loss), ko ? "진 매매" : "losing trades")}
            {cell(ko ? "손익비" : "Win/loss ratio", stats.ratio == null ? "—" : stats.ratio.toFixed(2), "text-foreground",
              ko ? "평균 수익 ÷ |평균 손실|" : "avg win ÷ |avg loss|")}
          </dl>
        )}
        <p className="text-[11px] text-muted-foreground">
          {note ?? (ko ? "매매별 수익률 통계이며 계좌 수익률과 다릅니다." : "Per-trade statistics; not an account return.")}
        </p>
      </CardContent>
    </Card>
  )
}

function AccountCard({ s3, market }: { s3: Season3Block; market: Market }) {
  const ko = useKo()
  const money = (v: number) => formatCurrency(v, market, ko ? "ko" : "en")
  const a = s3.account
  const [n1, n2] = s3.index_names
  const title = ko ? "실계좌 성과 (대표 계좌)" : "Account performance (primary account)"
  const basis = ko
    ? "수익률 기준: 매일 장 마감 평가액의 시간가중수익률(입출금 제외, 수수료·세금 차감, 평가손익 포함). 지수는 가격지수입니다."
    : "Basis: time-weighted return on each day's closing valuation (transfers excluded, after fees and taxes, unrealized P&L included). Indices are price indices."

  let body
  if (!a) {
    body = <p className="text-sm text-muted-foreground">{ko ? "평가액 기록을 읽지 못해 이번에는 표시하지 않습니다." : "The valuation record could not be read; not shown this time."}</p>
  } else if (a.days === 0) {
    body = (
      <p className="text-sm text-muted-foreground">
        {ko
          ? `첫 거래일 마감 뒤부터 표시합니다 (기준 ${a.base_date} 평가액 ${money(a.base_value)}).`
          : `Shown after the first session closes (base ${a.base_date} valuation ${money(a.base_value)}).`}
      </p>
    )
  } else {
    const stat = (label: string, value: string, cls = "text-foreground") => (
      <div className="min-w-0">
        <dt className="text-xs text-muted-foreground">{label}</dt>
        <dd className={`mt-1 font-mono tabular-nums text-lg ${cls}`}>{value}</dd>
      </div>
    )
    body = (
      <div className="space-y-4">
        <p className="text-xs text-muted-foreground">
          {ko
            ? `산출 기간: ${a.base_date} 종가 ~ ${a.as_of} 종가 (${a.days}거래일)`
            : `Period: ${a.base_date} close to ${a.as_of} close (${a.days} sessions)`}
        </p>
        <dl className="grid grid-cols-2 sm:grid-cols-4 gap-4">
          {stat(ko ? "계좌 누적 수익률" : "Account return", signed(a.twr_pct), toneClass(a.twr_pct))}
          {n1 && stat(ko ? `같은 기간 ${n1}` : `${n1}, same period`, signed(a.indexes[n1]))}
          {n2 && stat(ko ? `같은 기간 ${n2}` : `${n2}, same period`, signed(a.indexes[n2]))}
          {stat(ko ? "최대 낙폭" : "Max drawdown", signed(a.mdd_pct), toneClass(a.mdd_pct))}
        </dl>
        <p className="text-xs text-muted-foreground">
          {ko
            ? `투입 원금 ${money(a.invested)} (시작 평가액 ${money(a.base_value)}, 입출금 ${a.net_flow >= 0 ? "+" : "−"}${money(Math.abs(a.net_flow))}) · 평가액 ${money(a.value)}`
            : `Invested ${money(a.invested)} (starting value ${money(a.base_value)}, net transfers ${a.net_flow >= 0 ? "+" : "−"}${money(Math.abs(a.net_flow))}) · value ${money(a.value)}`}
        </p>
        {a.stopped_early && (
          <p className="text-xs text-muted-foreground">
            {ko ? "입출금 확인이 필요한 날이 있어 그 전날까지만 계산했습니다." : "A day with an unconfirmed transfer stops the calculation the day before."}
          </p>
        )}
        <ResponsiveContainer width="100%" height={320}>
          <LineChart data={s3.curve} margin={{ top: 8, right: 16, bottom: 0, left: 0 }}>
            <CartesianGrid vertical={false} stroke="var(--border)" />
            <XAxis dataKey="date" tick={AXIS_TICK} tickLine={false} axisLine={false} tickMargin={8} minTickGap={40}
              tickFormatter={(v: string) => `${Number(v.slice(5, 7))}/${Number(v.slice(8, 10))}`} />
            <YAxis tick={AXIS_TICK} tickLine={false} axisLine={false} width={52}
              tickFormatter={(v: number) => `${v > 0 ? "+" : ""}${v.toFixed(1)}%`} />
            <ReferenceLine y={0} stroke="var(--muted-foreground)" strokeOpacity={0.4} />
            <Tooltip
              content={({ active, payload, label }) => {
                if (!active || !payload?.length) return null
                const row = payload[0].payload as Season3Block["curve"][number]
                return (
                  <div className="rounded-md border border-border bg-popover px-3 py-2 text-xs shadow-md">
                    <div className="mb-1.5 font-mono text-muted-foreground">{String(label)}</div>
                    <div className="grid grid-cols-[auto_auto] gap-x-4 gap-y-0.5">
                      <span className="text-muted-foreground">{ko ? "계좌" : "Account"}</span>
                      <span className={`text-right font-mono tabular-nums ${toneClass(row.account)}`}>{signed(row.account)}</span>
                      {n1 && <><span className="text-muted-foreground">{n1}</span><span className="text-right font-mono tabular-nums">{signed(row.idx1)}</span></>}
                      {n2 && <><span className="text-muted-foreground">{n2}</span><span className="text-right font-mono tabular-nums">{signed(row.idx2)}</span></>}
                    </div>
                  </div>
                )
              }}
            />
            <Line type="monotone" dataKey="idx2" name={n2} stroke="var(--muted-foreground)" strokeOpacity={0.55} strokeWidth={1.25} strokeDasharray="2 3" dot={false} isAnimationActive={false} connectNulls />
            <Line type="monotone" dataKey="idx1" name={n1} stroke="var(--muted-foreground)" strokeWidth={1.25} strokeDasharray="5 4" dot={false} isAnimationActive={false} connectNulls />
            <Line type="monotone" dataKey="account" name={ko ? "계좌" : "Account"} stroke="var(--chart-1)" strokeWidth={2} dot={false} isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
        <p className="text-[11px] text-muted-foreground">
          {ko
            ? `실선: 계좌 · 긴 점선: ${n1 ?? ""} · 짧은 점선: ${n2 ?? ""} (모두 ${a.base_date} 종가 기준)`
            : `Solid: account · long dash: ${n1 ?? ""} · short dash: ${n2 ?? ""} (all from the ${a.base_date} close)`}
        </p>
        {s3.monthly.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-muted-foreground">
                  <th className="text-left font-normal py-1">{ko ? "월" : "Month"}</th>
                  {s3.monthly.map((m) => <th key={m.month} className="text-right font-normal py-1 px-2 font-mono">{m.month}</th>)}
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td className="py-1 text-muted-foreground">{ko ? "월간 수익률" : "Monthly return"}</td>
                  {s3.monthly.map((m) => (
                    <td key={m.month} className={`text-right py-1 px-2 font-mono tabular-nums ${toneClass(m.return_pct)}`}>{signed(m.return_pct)}</td>
                  ))}
                </tr>
              </tbody>
            </table>
          </div>
        )}
      </div>
    )
  }

  return (
    <Card className="gap-0 py-0 rounded-lg shadow-none">
      <CardHeader className="px-5 pt-4 pb-2 space-y-1">
        <CardTitle className="text-sm font-medium">{title}</CardTitle>
        <p className="text-xs text-muted-foreground">{basis}</p>
      </CardHeader>
      <CardContent className="px-5 pb-5">{body}</CardContent>
    </Card>
  )
}

export function AccountRiskCard({ s3 }: { s3: Season3Block }) {
  const ko = useKo()
  const days = s3.account?.days ?? 0
  const r = s3.risk
  return (
    <Card className="gap-0 py-0 rounded-lg shadow-none">
      <CardHeader className="px-5 pt-4 pb-2 space-y-1">
        <CardTitle className="text-sm font-medium">{ko ? "실계좌 위험 지표 (대표 계좌 평가액 기준)" : "Account risk (primary account valuation)"}</CardTitle>
        <p className="text-xs text-muted-foreground">
          {ko ? `일간 수익률로 계산하며 ${s3.risk_min_sessions}거래일이 쌓인 뒤 표시합니다.` : `From daily returns; shown after ${s3.risk_min_sessions} sessions.`}
        </p>
      </CardHeader>
      <CardContent className="px-5 pb-5">
        {!r ? (
          <p className="text-sm text-muted-foreground">
            {ko ? `현재 ${days}거래일입니다.` : `${days} sessions so far.`}
          </p>
        ) : (
          <dl className="grid grid-cols-2 sm:grid-cols-4 gap-4">
            {[
              [ko ? "최대 낙폭" : "Max drawdown", signed(s3.account?.mdd_pct)],
              [ko ? "연환산 변동성 (계좌)" : "Annualized volatility (account)", `${r.volatility_pct.toFixed(1)}%`],
              [ko ? `연환산 변동성 (${s3.index_names[0]})` : `Annualized volatility (${s3.index_names[0]})`, `${r.benchmark_volatility_pct.toFixed(1)}%`],
              [ko ? `베타 (${s3.index_names[0]} 대비)` : `Beta vs ${s3.index_names[0]}`, r.beta == null ? "—" : r.beta.toFixed(2)],
            ].map(([label, value]) => (
              <div key={label} className="min-w-0">
                <dt className="text-xs text-muted-foreground">{label}</dt>
                <dd className="mt-1 font-mono tabular-nums text-lg text-foreground">{value}</dd>
              </div>
            ))}
          </dl>
        )}
      </CardContent>
    </Card>
  )
}

export function CarriedTradesCard({ s3 }: { s3: Season3Block }) {
  const ko = useKo()
  if (!s3.carried_stats?.count) return null
  return (
    <TradeStatsCard
      stats={s3.carried_stats}
      title={ko ? "시즌2에서 넘어온 종목의 청산 (시즌3 통계에서 제외)" : "Closed positions carried over from season 2 (not in season 3 statistics)"}
      note={ko
        ? "시즌2 매수가부터 계산해 시즌2에 오르내린 몫이 들어 있습니다. 계좌 수익률과 다릅니다."
        : "Measured from the season 2 buy price, so it includes moves made in season 2. Not an account return."}
    />
  )
}

export function PreviousSeasonCard({ s3 }: { s3: Season3Block }) {
  const ko = useKo()
  const p = s3.previous
  if (!p.count) return null
  return (
    <TradeStatsCard
      stats={p}
      title={ko ? `지난 시즌 청산 매매 (${p.from} ~ ${p.to}, 보관)` : `Previous season closed trades (${p.from} to ${p.to}, archive)`}
      note={ko
        ? "지난 시즌 시뮬레이터의 매매별 통계입니다. 시즌3부터 계좌 수익률 기준이 바뀌어 지난 시즌 누적 수익률은 싣지 않습니다."
        : "Per-trade statistics of the previous season's simulator. Season 3 changed the return basis, so the previous cumulative return is not shown."}
    />
  )
}

export function Season3Dashboard({ data, market, onStockClick }: {
  data: DashboardData
  market: Market
  onStockClick: (stock: Holding, isReal: boolean) => void
}) {
  const ko = useKo()
  const s3 = data.season3 as Season3Block
  const start = s3.start.replaceAll("-", ".")
  const parked = data.summary.real_trading.parked_amount || 0
  return (
    <div className="space-y-5">
      <p className="text-sm text-muted-foreground">
        <span className="font-medium text-foreground">{ko ? "시즌3" : "Season 3"}</span>
        {ko ? ` · ${start} 시작` : ` · started ${start}`}
        {s3.account?.as_of && (ko ? ` · 기준일 ${s3.account.as_of}` : ` · as of ${s3.account.as_of}`)}
      </p>

      <AccountCard s3={s3} market={market} />
      {parked > 0 && (
        <p className="text-sm text-muted-foreground">
          {ko ? "대기 자금(단기채)" : "Parked in T-bill funds"}{" "}
          <span className="font-mono tabular-nums text-foreground">{formatCurrency(parked, market, ko ? "ko" : "en")}</span>
        </p>
      )}
      {data.real_portfolio?.length > 0 && (
        <HoldingsTable
          holdings={data.real_portfolio}
          onStockClick={(stock) => onStockClick(stock, true)}
          title={ko ? "실계좌 보유 종목 (대표 계좌)" : "Account holdings (primary account)"}
          isRealTrading={true}
          market={market}
          seasonLabel="Season 3"
        />
      )}
      <Season3Notice kind="account" />

      <div className="pt-4 space-y-5 border-t border-border">
        <div>
          <h2 className="text-base font-semibold tracking-tight text-foreground">
            {ko ? "프리즘 시뮬레이터 (가상 운용, 자금 10칸 기준)" : "PRISM simulator (virtual, 10-slot capital)"}
          </h2>
          <p className="text-xs text-muted-foreground">
            {ko ? "실계좌와 별개인 가상 운용 기록입니다. 금액·체결이 실계좌와 다를 수 있습니다." : "A virtual record separate from the real account; amounts and fills can differ."}
          </p>
        </div>
        <TradeStatsCard stats={s3.simulator_stats} title={ko ? `청산 매매 통계 (시즌3, ${s3.start} 이후 매수)` : `Closed-trade statistics (season 3, bought since ${s3.start})`} />
        <CarriedTradesCard s3={s3} />
        <HoldingsTable
          holdings={data.holdings}
          onStockClick={(stock) => onStockClick(stock, false)}
          title={ko ? "시뮬레이터 보유 종목" : "Simulator holdings"}
          isRealTrading={false}
          market={market}
          maxHoldings={data.summary.portfolio.max_holdings}
        />
        <PreviousSeasonCard s3={s3} />
        <Season3Notice kind="simulator" />
      </div>

      <OperatingCostsCard costs={data.operating_costs} />
    </div>
  )
}
