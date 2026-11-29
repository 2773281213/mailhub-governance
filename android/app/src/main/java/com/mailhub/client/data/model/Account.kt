package com.mailhub.client.data.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class Account(
    val id: Int = 0,
    val name: String = "",
    val provider: String = "",
    val email: String = "",
    @SerialName("imap_host") val imapHost: String = "",
    @SerialName("imap_port") val imapPort: Int = 993,
    @SerialName("auth_type") val authType: String = "password",
    @SerialName("poll_interval") val pollInterval: Int = 300,
    val color: String = "#38bdf8",
    @SerialName("has_secret") val hasSecret: Boolean = false,
    // 后端 accounts.enabled 是 SQLite INTEGER 0/1，用 [IntAsBooleanSerializer] 兼容两种写法
    @Serializable(with = IntAsBooleanSerializer::class) val enabled: Boolean = true,
    @SerialName("last_sync") val lastSync: Double = 0.0,
    @SerialName("last_error") val lastError: String = "",
    val total: Int = 0,
    val unread: Int = 0,
    @SerialName("sync_state") val syncState: SyncState = SyncState(),
)

@Serializable
data class SyncState(
    val state: String = "idle",
    val msg: String = "",
    val ts: Double = 0.0,
    @SerialName("new") val newCount: Int = 0,
)
