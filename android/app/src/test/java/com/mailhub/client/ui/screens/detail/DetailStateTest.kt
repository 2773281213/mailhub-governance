package com.mailhub.client.ui.screens.detail

import com.mailhub.client.data.net.ApiError
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 详情页的纯规则：风险邮件一律不显示验证码区块。
 * 钓鱼邮件里的「验证码」是攻击者写进正文的，做成大号数字加复制按钮等于帮着骗人。
 */
class DetailStateTest {

    @Test
    fun riskyMailNeverShowsTheOtpBlock() {
        // 即使 otpCode 不为空，风险邮件也不显示（服务端已经清零，客户端再挡一层）
        assertFalse(showsOtpBlock(isRisky = true, otpCode = "482913"))
        assertFalse(showsOtpBlock(isRisky = true, otpCode = ""))
    }

    @Test
    fun safeMailShowsTheOtpBlockOnlyWhenThereIsACode() {
        assertTrue(showsOtpBlock(isRisky = false, otpCode = "482913"))
        assertFalse(showsOtpBlock(isRisky = false, otpCode = ""))
        assertFalse(showsOtpBlock(isRisky = false, otpCode = "   "))
    }

    @Test
    fun riskyScreenshotFixtureKeepsTheCodeSoTheRuleIsVisible() {
        val message = riskyDetail()

        // 风险截图（detail_risk_*）的示例数据保留 otpCode，用来证明它确实被隐藏了
        assertTrue("风险示例数据要保留验证码", message.otpCode.isNotBlank())
        assertTrue(message.isRisky)
        assertFalse(showsOtpBlock(message.isRisky, message.otpCode))
    }

    @Test
    fun actionErrorDistinguishesMissingRouteFromMissingMessage() {
        assertEquals(
            UnsupportedServerFeatureText,
            detailActionErrorText(ApiError.Server(404, "Not Found")),
        )
        assertEquals(
            UnsupportedServerFeatureText,
            detailActionErrorText(ApiError.Server(404, null)),
        )
        assertEquals(
            "邮件不存在",
            detailActionErrorText(ApiError.Server(404, "邮件不存在")),
        )
    }

    @Test
    fun unsubscribeHostIsTakenFromTheNormalizedTargetWithoutDecoding() {
        assertEquals("xn--fiqs8s.example", unsubscribeTargetHost("https://xn--fiqs8s.example/u?t=1"))
        assertEquals("退订.example", unsubscribeTargetHost("https://退订.example/u"))
        assertEquals("list.example.com", unsubscribeTargetHost("https://list.example.com?x=1"))
        assertEquals(null, unsubscribeTargetHost("mailto:leave@example.com"))
        assertEquals(null, unsubscribeTargetHost("https:///u"))
        assertTrue(needsIdnNotice("xn--fiqs8s.example"))
        assertTrue(needsIdnNotice("XN--FIQS8S.example"))
        assertTrue(needsIdnNotice("退订.example"))
        assertFalse(needsIdnNotice("list.example.com"))
        assertEquals("退订.example（国际化域名，请核对）", unsubscribeHostText("退订.example"))
    }

    @Test
    fun unsubscribeConfirmAndStatusTextsCarryHostTimeAndPrivacyNotice() {
        val message = unsubscribeDetail().copy(senderName = "Weekly", unsubscribedTs = 1_700_000_000.0)
        val confirm = unsubscribeConfirmText(message, "list.example.com")
        assertTrue(confirm.contains("真实发件人：digest@example.com（显示名：Weekly）"))
        assertTrue(confirm.contains("退订目标：list.example.com"))
        assertTrue(confirm.contains("无法撤销"))
        assertTrue(confirm.contains("公网 IP"))
        assertTrue(confirm.contains("收到过这封邮件"))
        assertEquals(
            "✓ 已于 2023-11-15 06:13 提交一键退订（list.example.com）",
            unsubscribeStatusText(message, "Asia/Shanghai"),
        )
        assertFalse(canOneClickUnsubscribe(message))
        assertTrue(canOneClickUnsubscribe(unsubscribeDetail()))
        assertFalse(canOneClickUnsubscribe(unsubscribeDetail().copy(unsubscribeKind = "https_link")))
    }

    @Test
    fun unsubscribeSectionIsHiddenForRiskyAndSuspiciousMessages() {
        assertTrue(showsUnsubscribeSection(unsubscribeDetail()))
        assertFalse(showsUnsubscribeSection(unsubscribeDetail().copy(riskLevel = "medium")))
        assertFalse(showsUnsubscribeSection(unsubscribeDetail().copy(category = "可疑", riskLevel = "none")))
        assertTrue(showsUnsubscribeSection(plainDetail().copy(unsubscribe = 1)))
    }

    @Test
    fun unsubscribeErrorsExplainEachConflictAndUpstreamStatus() {
        assertEquals(
            "这封邮件的退订请求正在处理中，请勿重复提交。",
            unsubscribeActionErrorText(ApiError.Conflict("busy", "in_progress")),
        )
        assertTrue(unsubscribeActionErrorText(ApiError.Conflict("confirm", "confirm_required")).contains("确认"))
        assertTrue(unsubscribeActionErrorText(ApiError.TooManyRequests(17)).contains("17 秒"))
        assertTrue(unsubscribeActionErrorText(ApiError.Server(502, "bad gateway")).contains("退订服务器暂时失败"))
        assertTrue(unsubscribeActionErrorText(ApiError.Server(504, "timeout")).contains("必须经代理"))
    }

    @Test
    fun decisionHelpersFormatTransitionAndSixMinistrySignals() {
        val first = sampleDecisions().first()
        assertEquals("其他 → 通知", decisionTransitionText(first))
        assertEquals(
            "自动发信 · 订阅信号 · 群发头 · 基线:通知 · 经AI复核",
            decisionEvidenceSummary(first.evidence),
        )
    }
}
