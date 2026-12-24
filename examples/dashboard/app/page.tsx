"use client"

import { useState, useEffect, Suspense } from "react"
import { useSearchParams, useRouter } from "next/navigation"
import { DashboardHeader } from "@/components/dashboard-header"
import { OperatingCostsCard } from "@/components/operating-costs-card"
import { MetricsCards } from "@/components/metrics-cards"
import { HoldingsTable } from "@/components/holdings-table"
import { InverseLaneCard } from "@/components/inverse-lane-card"
import { PerformanceChart } from "@/components/performance-chart"
import { AIDecisionsPage } from "@/components/ai-decisions-page"
import { TradingHistoryPage } from "@/components/trading-history-page"
import { WatchlistPage } from "@/components/watchlist-page"
import { TradingInsightsPage } from "@/components/trading-insights-page"
import { StanceLeaderboardPage } from "@/components/stance-leaderboard-page"
import { OpsReportPage } from "@/components/ops-report-page"
import { StockDetailModal } from "@/components/stock-detail-modal"
import { ProjectFooter } from "@/components/project-footer"
import { Season3Dashboard } from "@/components/season3-panels"
import { useLanguage } from "@/components/language-provider"
import { useMarket } from "@/components/market-selector"
import { TriggerReliabilityBadge } from "@/components/trigger-reliability-badge"
import type { DashboardData, Holding, Market, ObservabilityInsightsSnapshot } from "@/types/dashboard"

type TabType = "dashboard" | "ai-decisions" | "trading" | "watchlist" | "insights" | "ops-report" | "stance"
const VALID_TABS: TabType[] = ["dashboard", "ai-decisions", "trading", "watchlist", "insights", "ops-report", "stance"]

// Get data file path based on market and language
function getDataFilePath(market: Market, language: string): string {
  if (market === "US") {
    return language === "en" ? "/us_dashboard_data_en.json" : "/us_dashboard_data.json"
  } else {
    return language === "en" ? "/dashboard_data_en.json" : "/dashboard_data.json"
  }
}

// Suspense 경계를 위한 로딩 컴포넌트
function LoadingSpinner() {
  return (
    <div className="flex items-center justify-center min-h-screen">
      <div className="text-center">
        <div className="w-16 h-16 border-4 border-primary border-t-transparent rounded-full animate-spin mx-auto mb-4" />
        <p className="text-muted-foreground">Loading...</p>
      </div>
    </div>
  )
}

// 메인 대시보드 컴포넌트 (useSearchParams 사용)
function DashboardContent() {
  const { language, t } = useLanguage()
  const [market, setMarket] = useMarket()
  const searchParams = useSearchParams()
  const router = useRouter()
  const [data, setData] = useState<DashboardData | null>(null)
  const [observability, setObservability] = useState<ObservabilityInsightsSnapshot | null>(null)
  const [selectedStock, setSelectedStock] = useState<Holding | null>(null)
  const [isRealTrading, setIsRealTrading] = useState(false)
  const [dataError, setDataError] = useState<string | null>(null)

  // URL에서 탭 파라미터 읽기
  const tabParam = searchParams.get("tab") as TabType | null
  const activeTab: TabType = tabParam && VALID_TABS.includes(tabParam) ? tabParam : "dashboard"

  // 탭 변경 시 URL 업데이트
  const handleTabChange = (tab: TabType) => {
    const params = new URLSearchParams(searchParams.toString())
    if (tab === "dashboard") {
      params.delete("tab")
    } else {
      params.set("tab", tab)
    }
    const queryString = params.toString()
    router.push(queryString ? `?${queryString}` : "/", { scroll: false })
  }

  // Handle market change
  const handleMarketChange = (newMarket: Market) => {
    setMarket(newMarket)
  }

  useEffect(() => {
    const fetchData = async () => {
      try {
        setDataError(null)
        const dataFile = getDataFilePath(market, language)
        const response = await fetch(dataFile)

        if (!response.ok) {
          // US data file might not exist yet
          if (market === "US" && response.status === 404) {
            setDataError(language === "ko"
              ? "미국 시장 데이터가 아직 없습니다. 곧 추가될 예정입니다."
              : "US market data is not available yet. Coming soon."
            )
            setData(null)
            return
          }
          throw new Error(`HTTP ${response.status}`)
        }

        const jsonData = await response.json()
        setData(jsonData)
        try {
          const observabilityResponse = await fetch("/observability_insights.json", {
            cache: "no-store",
          })
          if (observabilityResponse.ok) {
            setObservability(await observabilityResponse.json())
          } else {
            setObservability(null)
          }
        } catch {
          // Observability is an optional, independent data plane.
          setObservability(null)
        }
      } catch (error) {
        console.error("[v0] Failed to fetch dashboard data:", error)
        if (market === "US") {
          setDataError(language === "ko"
            ? "미국 시장 데이터를 불러올 수 없습니다."
            : "Failed to load US market data."
          )
        }
      }
    }

    fetchData()
    const interval = setInterval(fetchData, 5 * 60 * 1000) // 5분마다 갱신

    return () => clearInterval(interval)
  }, [language, market])

  const handleStockClick = (stock: Holding, isReal: boolean) => {
    setSelectedStock(stock)
    setIsRealTrading(isReal)
  }

  // Stance and the ops report are standalone public surfaces. Keep them available
  // even when the unrelated portfolio data feed is missing or delayed.
  if (activeTab === "stance" || activeTab === "ops-report") {
    return (
      <div className="min-h-screen w-full max-w-[100vw] overflow-x-hidden bg-background">
        <DashboardHeader
          activeTab={activeTab}
          onTabChange={handleTabChange}
          lastUpdated={data?.generated_at}
          market={market}
          onMarketChange={handleMarketChange}
        />
        <main className="container mx-auto w-full min-w-0 max-w-[1600px] px-4 py-6">
          {activeTab === "stance" ? <StanceLeaderboardPage /> : <OpsReportPage />}
        </main>
        <ProjectFooter />
      </div>
    )
  }

  if (dataError) {
    return (
      <div className="min-h-screen bg-background">
        <DashboardHeader
          activeTab={activeTab}
          onTabChange={handleTabChange}
          market={market}
          onMarketChange={handleMarketChange}
        />
        <div className="flex items-center justify-center min-h-[calc(100vh-200px)]">
          <div className="text-center p-8 rounded-lg border border-border/50 bg-card max-w-md">
            <div className="text-4xl mb-4">{market === "US" ? "🇺🇸" : "🇰🇷"}</div>
            <p className="text-muted-foreground">{dataError}</p>
            <p className="text-sm text-muted-foreground/70 mt-2">
              {language === "ko"
                ? "다른 시장을 선택하거나 나중에 다시 시도해 주세요."
                : "Please select another market or try again later."
              }
            </p>
          </div>
        </div>
      </div>
    )
  }

  if (!data) {
    return (
      <div className="flex items-center justify-center min-h-screen">
        <div className="text-center">
          <div className="w-16 h-16 border-4 border-primary border-t-transparent rounded-full animate-spin mx-auto mb-4" />
          <p className="text-muted-foreground">{t("loading.text")}</p>
        </div>
      </div>
    )
  }

  return (
    <div className="min-h-screen bg-background">
      <DashboardHeader
        activeTab={activeTab}
        onTabChange={handleTabChange}
        lastUpdated={data.generated_at}
        market={market}
        onMarketChange={handleMarketChange}
      />

      <main className="container mx-auto px-4 py-6 max-w-[1600px]">
        {activeTab === "dashboard" && data.season3 && (
          <Season3Dashboard data={data} market={market} onStockClick={handleStockClick} />
        )}

        {activeTab === "dashboard" && !data.season3 && (
          <div className="space-y-5">
            {/* 운영 비용 카드 - 최상단 배치 */}
            <OperatingCostsCard costs={data.operating_costs} />

            {/* 트리거 신뢰도 미니 배지 */}
            {data.trading_insights?.trigger_reliability && (
              <TriggerReliabilityBadge
                data={data.trading_insights.trigger_reliability}
                onNavigateToInsights={() => handleTabChange("insights")}
              />
            )}

            {/* 핵심 지표 카드 */}
            <MetricsCards
              summary={data.summary}
              realPortfolio={data.real_portfolio || []}
              tradingHistoryCount={data.trading_history?.length || 0}
              tradingHistoryTotalProfit={
                // Slot-weighted total behind the cumulative chart (chart % = this / 10)
                data.prism_performance?.at(-1)?.cumulative_realized_profit ??
                (data.trading_history?.reduce((sum, trade) => sum + trade.profit_rate, 0) || 0)
              }
              tradingHistoryAvgProfit={
                data.trading_history?.length > 0
                  ? data.trading_history.reduce((sum, trade) => sum + trade.profit_rate, 0) / data.trading_history.length
                  : 0
              }
              tradingHistoryAvgDays={
                data.trading_history?.length > 0
                  ? data.trading_history.reduce((sum, trade) => sum + trade.holding_days, 0) / data.trading_history.length
                  : 0
              }
              tradingHistoryWinRate={
                data.trading_history?.length > 0
                  ? (data.trading_history.filter(t => t.profit_rate > 0).length / data.trading_history.length) * 100
                  : 0
              }
              tradingHistoryWinCount={
                data.trading_history?.filter(t => t.profit_rate > 0).length || 0
              }
              tradingHistoryLossCount={
                data.trading_history?.filter(t => t.profit_rate <= 0).length || 0
              }
              market={market}
            />

            {/* 수익률 비교 차트 - 지표 바로 아래 */}
            <PerformanceChart
              data={data.market_condition}
              prismPerformance={data.prism_performance}
              holdings={data.holdings}
              summary={data.summary}
              market={market}
            />

            {/* 실전투자 포트폴리오 - 최우선 표시 */}
            {data.real_portfolio && data.real_portfolio.length > 0 && (
              <HoldingsTable
                holdings={data.real_portfolio}
                onStockClick={(stock) => handleStockClick(stock, true)}
                title={t("table.realPortfolio")}
                isRealTrading={true}
                market={market}
              />
            )}

            {/* 프리즘 시뮬레이터 */}
            <HoldingsTable
              holdings={data.holdings}
              onStockClick={(stock) => handleStockClick(stock, false)}
              title={t("table.simulator")}
              isRealTrading={false}
              market={market}
              maxHoldings={data.summary.portfolio.max_holdings}
            />

          </div>
        )}

        {activeTab === "dashboard" && (
          <div className="mt-5">
            <InverseLaneCard
              lane={data.inverse}
              stockHoldings={data.holdings?.length || 0}
              trades={data.trading_history || []}
              market={market}
            />
          </div>
        )}

        {activeTab === "ai-decisions" && <AIDecisionsPage data={data} market={market} />}

        {activeTab === "trading" && <TradingHistoryPage history={data.trading_history} summary={data.summary} prismPerformance={data.prism_performance} marketCondition={data.market_condition} market={market} season3={data.season3} />}

        {activeTab === "watchlist" && <WatchlistPage watchlist={data.watchlist} market={market} />}

        {activeTab === "insights" && data.trading_insights && (
          <TradingInsightsPage
            data={data.trading_insights}
            market={market}
            observability={observability}
          />
        )}

      </main>

      {/* 프로젝트 소개 Footer */}
      <ProjectFooter />

      {selectedStock && (
        <StockDetailModal
          stock={selectedStock}
          onClose={() => setSelectedStock(null)}
          isRealTrading={isRealTrading}
          market={market}
        />
      )}
    </div>
  )
}

// 메인 페이지 컴포넌트 - Suspense 경계로 래핑
export default function Page() {
  return (
    <Suspense fallback={<LoadingSpinner />}>
      <DashboardContent />
    </Suspense>
  )
}
