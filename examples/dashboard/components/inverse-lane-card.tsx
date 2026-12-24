"use client"

import { useEffect, useState } from "react"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Badge } from "@/components/ui/badge"
import { useLanguage } from "@/components/language-provider"
import type { InverseLane, Market, Trade } from "@/types/dashboard"

const STATUS_EN: Record<string, string> = { ORDERED_BUY: "Buy ordered", OPEN: "Holding", ORDERED_SELL: "Sell ordered" }
const CLOSED_SHOWN = 10

// Inverse ETF positions keep their own ledger: listed apart from the stock rows, with one combined line.
// The batch server exports the view to public/inverse_lane_<market>.json (same route as the re-entry watch file).
export function InverseLaneCard({
  stockHoldings,
  trades,
  market,
}: {
  stockHoldings: number
  trades: Trade[]
  market: Market
}) {
  const { language } = useLanguage()
  const ko = language === "ko"
  const [lane, setLane] = useState<InverseLane | null>(null)

  useEffect(() => {
    let active = true
    setLane(null)
    fetch(`/inverse_lane_${market.toLowerCase()}.json`, { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .catch(() => null)
      .then((value: InverseLane | null) => {
        if (active) setLane(value)
      })
    return () => {
      active = false
    }
  }, [market])

  const open = lane?.open ?? []
  const closed = lane?.closed ?? []
  const stats = lane?.stats
  if (open.length === 0 && closed.length === 0) return null

  const unknown = ko ? "확인 안 됨" : "Unknown"
  const price = (v: number | null) =>
    v == null ? unknown : market === "US" ? `$${v.toFixed(2)}` : `${Math.round(v).toLocaleString()}${ko ? "원" : " KRW"}`
  // Sign and arrow carry the direction, not colour alone
  const pct = (v: number | null) => (v == null ? unknown : `${v > 0 ? "▲ +" : v < 0 ? "▼ " : ""}${(v * 100).toFixed(2)}%`)
  const days = (v: number | null) => (v == null ? unknown : ko ? `${v}일` : `${v}d`)
  const head = "text-right text-xs font-normal text-muted-foreground"

  const stockWins = trades.filter((t) => t.profit_rate > 0).length
  const allTrades = trades.length + (stats?.trades ?? 0)
  const allWinRate = allTrades > 0 ? ((stockWins + (stats?.wins ?? 0)) / allTrades) * 100 : null

  return (
    <Card className="gap-0 py-0 rounded-lg shadow-none">
      <CardHeader className="px-5 pt-4 pb-3">
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle className="text-sm font-medium">{ko ? "인버스" : "Inverse"}</CardTitle>
          <Badge variant="outline" className="text-xs font-normal text-muted-foreground">
            {ko ? "별도 장부" : "Separate ledger"}
          </Badge>
          <span className="ml-auto text-xs text-muted-foreground font-mono tabular-nums">{lane?.as_of}</span>
        </div>
        <p className="text-xs text-muted-foreground">
          {ko
            ? "하락 신호가 났을 때만 짧게 드는 인버스 상품입니다. 주식 종목과 따로 기록하며, 아래 합산 줄에서 함께 볼 수 있습니다."
            : "Inverse products held briefly on a decline signal. Recorded apart from the stock rows; the combined line below shows both."}
        </p>
      </CardHeader>
      <CardContent className="px-0 pb-3">
        {open.length > 0 ? (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="hover:bg-transparent">
                  <TableHead className="pl-5 text-xs font-normal text-muted-foreground">{ko ? "상품" : "Product"}</TableHead>
                  <TableHead className={head}>{ko ? "상태" : "Status"}</TableHead>
                  <TableHead className={`hidden sm:table-cell ${head}`}>{ko ? "매수가" : "Entry"}</TableHead>
                  <TableHead className={`hidden sm:table-cell ${head}`}>{ko ? "현재가" : "Last"}</TableHead>
                  <TableHead className={head}>{ko ? "수익률" : "Return"}</TableHead>
                  <TableHead className={`pr-5 ${head}`}>{ko ? "보유" : "Held"}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {open.map((o) => (
                  <TableRow key={`${o.code}-${o.opened}`} className="font-mono tabular-nums text-[13px]">
                    <TableCell className="pl-5 font-sans whitespace-normal">
                      <p className="font-medium text-foreground">{ko ? o.label : o.code}</p>
                      <p className="text-xs text-muted-foreground">{ko ? o.signal : o.opened}</p>
                    </TableCell>
                    <TableCell className="text-right font-sans">
                      <Badge variant="outline" className="text-xs font-normal">
                        {ko ? o.status_label : STATUS_EN[o.status] ?? o.status}
                      </Badge>
                    </TableCell>
                    <TableCell className="hidden sm:table-cell text-right text-muted-foreground">{price(o.entry_price)}</TableCell>
                    <TableCell className="hidden sm:table-cell text-right text-muted-foreground">{price(o.current_price)}</TableCell>
                    <TableCell className="text-right">{o.status === "ORDERED_BUY" ? "—" : pct(o.ret)}</TableCell>
                    <TableCell className="pr-5 text-right text-muted-foreground">{o.status === "ORDERED_BUY" ? "—" : days(o.days)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        ) : (
          <p className="px-5 pb-2 text-sm text-muted-foreground">{ko ? "보유 중인 인버스가 없습니다." : "No inverse position."}</p>
        )}

        {closed.length > 0 && (
          <>
            <p className="px-5 pt-3 pb-1 text-xs font-medium">
              {ko ? "청산한 인버스" : "Closed inverse trades"} {closed.length}
            </p>
            <div className="overflow-x-auto">
              <Table>
                <TableBody>
                  {closed.slice(-CLOSED_SHOWN).reverse().map((c) => (
                    <TableRow key={`${c.code}-${c.opened}`} className="font-mono tabular-nums text-[13px]">
                      <TableCell className="pl-5 font-sans whitespace-normal">
                        <p className="font-medium text-foreground">{ko ? c.label : c.code}</p>
                        <p className="text-xs text-muted-foreground">
                          {c.filled ?? unknown} → {c.closed ?? unknown}
                          {ko && c.reason ? ` · ${c.reason}` : ""}
                        </p>
                      </TableCell>
                      <TableCell className="hidden sm:table-cell text-right text-muted-foreground">
                        {price(c.entry_price)} → {price(c.exit_price)}
                      </TableCell>
                      <TableCell className="text-right">{pct(c.ret)}</TableCell>
                      <TableCell className="pr-5 text-right text-muted-foreground">{days(c.days)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          </>
        )}

        <div className="px-5 pt-3 space-y-1 text-xs text-muted-foreground">
          {stats && stats.trades > 0 && (
            <p>
              {ko ? "인버스만" : "Inverse only"}: {stats.trades}
              {ko ? "건 · 승률 " : " trades · win rate "}
              {((stats.win_rate ?? 0) * 100).toFixed(0)}% · {ko ? "평균 수익 " : "avg win "}
              {pct(stats.avg_win)} / {ko ? "평균 손실 " : "avg loss "}
              {pct(stats.avg_loss)}
              {stats.payoff != null ? ` / ${ko ? "손익비" : "payoff"} ${stats.payoff.toFixed(2)}` : ""}
            </p>
          )}
          {stats && stats.unknown > 0 && (
            <p>{ko ? `수익률 확인 안 된 청산 ${stats.unknown}건` : `${stats.unknown} closed trades with unknown return`}</p>
          )}
          <p>
            {ko ? "주식 + 인버스 합산" : "Stocks + inverse"}: {ko ? "보유 " : "holdings "}
            {stockHoldings} + {open.length} = {stockHoldings + open.length}
            {stats && stats.trades > 0 && allWinRate != null
              ? ` · ${ko ? "청산 매매 " : "closed trades "}${trades.length} + ${stats.trades} = ${allTrades} · ${ko ? "승률" : "win rate"} ${allWinRate.toFixed(1)}%`
              : ""}
          </p>
        </div>
      </CardContent>
    </Card>
  )
}
