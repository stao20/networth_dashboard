import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from typing import Dict, List

from config import Config
from utils.auth import current_session, display_name, signed_out_message
from utils.db import ProfileEmailTaken
from utils.currency import get_currency_list, convert_currency, format_currency, get_currency_display_name
from utils.tracker_balances import (
    apply_account_value_edits,
    reuse_account_value_editor_snapshot,
    custom_group_members,
    custom_group_name_error,
    normalize_custom_groups,
)

db_handler = Config.DB_HANDLER

# Initialize session state for categories and accounts
if "categories" not in st.session_state:
    st.session_state.categories = []
if "accounts" not in st.session_state:
    st.session_state.accounts = []
if "active_tab" not in st.session_state:
    st.session_state.active_tab = "Overview"
if "analytics_custom_groups" not in st.session_state:
    st.session_state.analytics_custom_groups = []

def load_user_data(user_id: str):
    """Load user's categories and accounts"""
    st.session_state.categories = db_handler.get_user_categories(user_id)
    st.session_state.accounts = db_handler.get_user_accounts(user_id)

# Set page config for a wider layout
st.set_page_config(layout="wide", page_title="Net Worth Dashboard")

# Custom CSS
st.markdown("""
    <style>
    .stTabs [data-baseweb="tab-list"] {
        gap: 2px;
    }
    .stTabs [data-baseweb="tab"] {
        padding: 10px 20px;
        background-color: #f0f2f6;
        color: #31333F !important;
    }
    .stTabs [data-baseweb="tab"] p,
    .stTabs [data-baseweb="tab"] [data-testid="stMarkdownContainer"] {
        color: #31333F !important;
    }
    .stTabs [aria-selected="true"] {
        background-color: #4CAF50 !important;
        color: white !important;
    }
    .stTabs [aria-selected="true"] p,
    .stTabs [aria-selected="true"] [data-testid="stMarkdownContainer"] {
        color: white !important;
    }
    div[data-testid="stToolbar"] {
        display: none;
    }
    .st-emotion-cache-1y4p8pa {
        max-width: 100%;
    }
    /* Period toolbar styling */
    #period-toolbar [role="radiogroup"] {
        display: flex;
        gap: 6px;
        flex-wrap: wrap;
        align-items: center;
    }
    #period-toolbar [role="radiogroup"] label {
        padding: 4px 10px;
        border: 1px solid #e3e6eb;
        border-radius: 10px;
        background: #f7f9fc;
        color: #5f6c7b;
        cursor: pointer;
        transition: all .15s ease;
        font-weight: 500;
        font-size: 0.9rem;
        text-transform: uppercase;
    }
    #period-toolbar [role="radiogroup"] label:hover {
        background: #eef2f7;
    }
    #period-toolbar [role="radiogroup"] label[data-checked="true"]{
        background: #e8f5ec;
        color: #2c7a4b;
        border-color: #bfe3cc;
    }
    #period-toolbar {
        display: flex;
        justify-content: flex-start;
        align-items: center;
        gap: 8px;
        padding: 4px 0 0 0;
    }
    </style>
""", unsafe_allow_html=True)

# Authentication
st.title(
    "Net Worth Tracking Dashboard"
    + (":money_with_wings: " if Config.is_prod() else ":dollar:")
)

session = current_session()
if not session["user_id"]:
    st.warning(signed_out_message(session))
    st.stop()

user_id = session["user_id"]
user_email = session["email"]
user_name = display_name(session)
try:
    db_handler.get_or_create_user(user_id, user_email, user_name)
except ProfileEmailTaken:
    st.error(
        "An existing profile already uses this sign-in email. "
        "Those records have not been moved to this sign-in yet."
    )
    st.stop()
load_user_data(user_id)

with st.sidebar:
    st.write(f"Welcome, {user_name}!")

# Load account data before creating tabs
account_data = db_handler.load_account_data(user_id)

# Main navigation tabs
tabs = st.tabs([
    "📊 Overview",
    "🗂️ Categories & Accounts",
    "💰 Account Values",
    "📈 Analytics"
])

# Overview Tab
with tabs[0]:
    if not account_data.empty:
        # Summary metrics
        # Prepare net worth time series and change periods
        latest_date = account_data["date"].max()

        # Build daily forward-filled net worth series for change calculations (extend to today)
        net_worth_df = account_data.groupby("date")["value"].sum().reset_index()
        net_worth_df.columns = ["date", "net_worth"]
        net_worth_df["date"] = pd.to_datetime(net_worth_df["date"]).dt.normalize()
        net_worth_series = net_worth_df.set_index("date")["net_worth"].sort_index()
        if not net_worth_series.empty:
            today = pd.Timestamp("today").normalize()
            full_index = pd.date_range(net_worth_series.index.min(), today, freq="D")
            net_worth_series = net_worth_series.reindex(full_index).ffill()

        # Latest for metrics should be today's value (ffilled if missing)
        latest_total = float(net_worth_series.loc[pd.Timestamp("today").normalize()]) if not net_worth_series.empty else 0.0

        def compute_change(period_key: str):
            """Compute both percentage and absolute value change"""
            if net_worth_series.empty:
                return None, None
            latest_idx = pd.Timestamp("today").normalize()
            latest_val = float(net_worth_series.loc[latest_idx])
            # Determine comparison start date
            if period_key == "YTD":
                start_idx = latest_idx.replace(month=1, day=1)
            elif period_key == "1d":
                start_idx = latest_idx - pd.DateOffset(days=1)
            elif period_key == "1w":
                start_idx = latest_idx - pd.DateOffset(weeks=1)
            elif period_key == "1m":
                start_idx = latest_idx - pd.DateOffset(months=1)
            elif period_key == "3m":
                start_idx = latest_idx - pd.DateOffset(months=3)
            elif period_key == "1y":
                start_idx = latest_idx - pd.DateOffset(years=1)
            elif period_key == "3y":
                start_idx = latest_idx - pd.DateOffset(years=3)
            elif period_key == "5y":
                start_idx = latest_idx - pd.DateOffset(years=5)
            elif period_key == "MAX":
                start_idx = net_worth_series.index.min()
            else:
                return None, None
            # Clamp to available range
            if start_idx < net_worth_series.index.min():
                start_idx = net_worth_series.index.min()
            if start_idx > latest_idx:
                start_idx = latest_idx
            prior_val = float(net_worth_series.loc[start_idx])
            if prior_val == 0:
                return None, None
            value_change = latest_val - prior_val
            pct_change = (value_change / prior_val) * 100.0
            return value_change, pct_change

        # Period selector driving the metric and initial chart window
        period_options = ["1d", "1w", "1m", "3m", "YTD", "1y", "3y", "5y", "MAX"]
        current_period = st.session_state.get("networth_change_period_overview", "1m")
        st.radio(
            "Period",
            options=period_options,
            index=period_options.index(current_period) if current_period in period_options else 2,
            key="networth_change_period_overview",
            horizontal=True,
            label_visibility="hidden",
        )
        current_period = st.session_state.get("networth_change_period_overview", "1m")
        value_change, pct_change = compute_change(current_period)

        col1, col2, col3 = st.columns(3)
        
        with col1:
            if value_change is not None and pct_change is not None:
                sign = "+" if value_change >= 0 else "-"
                delta_text = f"{sign}£{abs(value_change):,.2f} ({pct_change:+.2f}%)"
            else:
                delta_text = "N/A"
            st.metric(
                "Current Net Worth (GBP)",
                f"£{latest_total:,.2f}",
                delta=delta_text
            )
        
        with col2:
            num_accounts = len(st.session_state.accounts)
            st.metric("Total Accounts", num_accounts)
        
        with col3:
            num_categories = len(st.session_state.categories)
            st.metric("Total Categories", num_categories)
        
        # Net Worth Chart
        st.subheader("Net Worth Trend")
        # Determine start date for chart range based on selection
        def get_start_date_for_chart(period_key: str):
            if net_worth_series.empty:
                return None
            latest_idx = net_worth_series.index.max()
            if period_key == "MAX":
                return None
            if period_key == "YTD":
                return latest_idx.replace(month=1, day=1)
            if period_key == "1d":
                return latest_idx - pd.DateOffset(days=1)
            if period_key == "1w":
                return latest_idx - pd.DateOffset(weeks=1)
            if period_key == "1m":
                return latest_idx - pd.DateOffset(months=1)
            if period_key == "3m":
                return latest_idx - pd.DateOffset(months=3)
            if period_key == "1y":
                return latest_idx - pd.DateOffset(years=1)
            if period_key == "3y":
                return latest_idx - pd.DateOffset(years=3)
            if period_key == "5y":
                return latest_idx - pd.DateOffset(years=5)
            return None

        # Always plot full history using the forward-filled series extended to today
        plot_df = net_worth_series.reset_index()
        plot_df.columns = ["date", "net_worth"]

        # Area chart for a look similar to stock charts
        fig_networth = px.area(
            plot_df,
            x="date",
            y="net_worth",
            title="Net Worth Over Time",
            markers=True,
        )
        fig_networth.update_layout(
            xaxis_title="Date",
            yaxis_title="Net Worth (GBP £)",
            hovermode="x unified"
        )
        fig_networth.update_traces(line=dict(width=2.5), marker=dict(size=5))
        # Highlight the latest data point
        latest_idx_for_plot = pd.Timestamp("today").normalize()
        if not net_worth_series.empty and latest_idx_for_plot in net_worth_series.index:
            latest_val_for_plot = float(net_worth_series.loc[latest_idx_for_plot])
            fig_networth.add_trace(go.Scatter(
                x=[latest_idx_for_plot],
                y=[latest_val_for_plot],
                mode="markers",
                marker=dict(size=10, color="#2E86AB", line=dict(color="#ffffff", width=2)),
                name="Latest",
                showlegend=False,
            ))
        # In-chart period selector (rangeselector)
        fig_networth.update_xaxes(
            rangeselector=dict(
                buttons=[
                    dict(count=1, label="1d", step="day", stepmode="backward"),
                    dict(count=7, label="1w", step="day", stepmode="backward"),
                    dict(count=1, label="1m", step="month", stepmode="backward"),
                    dict(count=3, label="3m", step="month", stepmode="backward"),
                    dict(step="year", stepmode="todate", label="YTD"),
                    dict(count=1, label="1y", step="year", stepmode="backward"),
                    dict(count=3, label="3y", step="year", stepmode="backward"),
                    dict(count=5, label="5y", step="year", stepmode="backward"),
                    dict(step="all", label="MAX"),
                ],
                bgcolor="#ffffff",
                activecolor="#e8f5ec",
                font=dict(color="#5f6c7b"),
            ),
            rangeslider=dict(visible=False),
        )
        # Set initial visible range to match the selected period
        start_visible = get_start_date_for_chart(current_period)
        if start_visible is not None:
            fig_networth.update_xaxes(range=[pd.to_datetime(start_visible), net_worth_series.index.max()])
        st.plotly_chart(fig_networth, use_container_width=True)

        
        # Distribution Analysis
        st.subheader("Current Distribution")
        latest_data = account_data[account_data["date"] == latest_date]
        
        col4, col5 = st.columns(2)
        with col4:
            category_totals = latest_data.groupby("category_name")["value"].sum()
            if not category_totals.empty:
                fig_category_pie = px.pie(
                    values=category_totals.values,
                    names=category_totals.index,
                    title="Category Distribution"
                )
                st.plotly_chart(fig_category_pie, use_container_width=True)
        
        with col5:
            account_totals = latest_data.groupby("account_name")["value"].sum()
            if not account_totals.empty:
                fig_account_pie = px.pie(
                    values=account_totals.values,
                    names=account_totals.index,
                    title="Account Distribution"
                )
                st.plotly_chart(fig_account_pie, use_container_width=True)
    else:
        st.info("No data available yet. Start by adding some accounts and their values!")

# Categories & Accounts Tab
with tabs[1]:
    st.subheader("Category Management")
    cat_col1, cat_col2 = st.columns(2)
    
    with cat_col1:
        with st.form("add_category_form"):
            new_category = st.text_input("New Category Name")
            submit_category = st.form_submit_button("Add Category")
            if submit_category and new_category:
                db_handler.create_category(user_id, new_category)
                load_user_data(user_id)
                st.success(f"Category '{new_category}' added successfully!")
    
    with cat_col2:
        if st.session_state.categories:
            with st.form("edit_category_form"):
                category_to_edit = st.selectbox(
                    "Select Category to Edit/Delete",
                    options=[cat["name"] for cat in st.session_state.categories],
                    key="category_select"
                )
                selected_category = next(cat for cat in st.session_state.categories if cat["name"] == category_to_edit)
                new_name = st.text_input("New Category Name", value=category_to_edit)
                
                col1, col2 = st.columns(2)
                with col1:
                    update_cat = st.form_submit_button("Update Category")
                with col2:
                    delete_cat = st.form_submit_button("Delete Category", type="secondary")
                
                if update_cat:
                    db_handler.update_category(selected_category["id"], new_name, user_id)
                    load_user_data(user_id)
                    st.success(f"Category updated to '{new_name}'!")
                elif delete_cat:
                    db_handler.delete_category(selected_category["id"], user_id)
                    load_user_data(user_id)
                    st.success(f"Category '{category_to_edit}' deleted!")
    
    st.divider()
    
    st.subheader("Account Management")
    acc_col1, acc_col2 = st.columns(2)
    
    with acc_col1:
        if st.session_state.categories:
            with st.form("add_account_form"):
                new_account_category = st.selectbox(
                    "Select Category",
                    options=[cat["name"] for cat in st.session_state.categories],
                    key="new_account_category"
                )
                selected_category = next(cat for cat in st.session_state.categories if cat["name"] == new_account_category)
                new_account_name = st.text_input("New Account Name")
                
                # Currency selection
                currency_options = get_currency_list()
                default_currency = 'GBP'
                selected_currency = st.selectbox(
                    "Currency",
                    options=currency_options,
                    index=currency_options.index(default_currency) if default_currency in currency_options else 0,
                    format_func=lambda x: f"{x} - {get_currency_display_name(x)}",
                    key="new_account_currency"
                )
                
                submit_account = st.form_submit_button("Add Account")
                
                if submit_account and new_account_name:
                    db_handler.create_account(user_id, selected_category["id"], new_account_name)
                    load_user_data(user_id)
                    st.success(f"Account '{new_account_name}' added successfully!")
    
    with acc_col2:
        if st.session_state.accounts:
            with st.form("edit_account_form"):
                account_to_edit = st.selectbox(
                    "Select Account to Edit/Delete",
                    options=[acc["name"] for acc in st.session_state.accounts],
                    key="account_select"
                )
                selected_account = next(acc for acc in st.session_state.accounts if acc["name"] == account_to_edit)
                new_account_name = st.text_input("New Account Name", value=account_to_edit)
                
                col1, col2 = st.columns(2)
                with col1:
                    update_acc = st.form_submit_button("Update Account")
                with col2:
                    delete_acc = st.form_submit_button("Delete Account", type="secondary")
                
                if update_acc:
                    db_handler.update_account(selected_account["id"], new_account_name, user_id)
                    load_user_data(user_id)
                    st.success(f"Account updated to '{new_account_name}'!")
                elif delete_acc:
                    db_handler.delete_account(selected_account["id"], user_id)
                    load_user_data(user_id)
                    st.success(f"Account '{account_to_edit}' deleted!")

def _reset_account_values_editor() -> None:
    """Drop the stable editor snapshot after rows are added or removed."""
    st.session_state.pop("account_values_editor_base", None)
    st.session_state.pop("account_values_saved", None)
    st.session_state["account_values_editor_gen"] = (
        int(st.session_state.get("account_values_editor_gen", 0)) + 1
    )


def _persist_account_value_editor_changes(user_id: str) -> None:
    """Save committed table edits before the script reruns."""
    saved = st.session_state.get("account_values_saved")
    editor_key = (
        f"account_values_editor_{int(st.session_state.get('account_values_editor_gen', 0))}"
    )
    editor_state = st.session_state.get(editor_key) or {}
    edited_rows = editor_state.get("edited_rows") or {}
    if saved is None or not edited_rows:
        return
    try:
        updated = apply_account_value_edits(
            saved,
            edited_rows,
            user_id=user_id,
            db_handler=db_handler,
        )
        if updated:
            for row_pos, changes in edited_rows.items():
                if isinstance(changes, dict) and "value" in changes:
                    saved.iat[
                        int(row_pos), saved.columns.get_loc("value")
                    ] = float(changes["value"])
            st.session_state.account_values_saved = saved
            st.session_state["account_values_save_msg"] = (
                "Updated the database with changes."
            )
    except Exception as e:
        st.session_state["account_values_save_error"] = str(e)


# Account Values Tab
with tabs[2]:
    st.subheader("Add/Update Account Values")
    st.info("💱 **Currency Support**: You can enter account values in any currency. They will be automatically converted to GBP (British Pounds) and stored in the database. All charts and displays show values in GBP.")
    with st.form("account_value_form"):
        val_col1, val_col2, val_col3, val_col4 = st.columns(4)
        
        with val_col1:
            date = st.date_input("Date")
        
        with val_col2:
            if st.session_state.accounts:
                account = st.selectbox(
                    "Select Account",
                    options=[acc["name"] for acc in st.session_state.accounts]
                )
                selected_account = next(acc for acc in st.session_state.accounts if acc["name"] == account)
        
        with val_col3:
            # Currency selection for the value
            currency_options = get_currency_list()
            default_currency = 'GBP'
            value_currency = st.selectbox(
                "Currency",
                options=currency_options,
                index=currency_options.index(default_currency) if default_currency in currency_options else 0,
                format_func=lambda x: f"{x} - {get_currency_display_name(x)}",
                key="value_currency"
            )
        
        with val_col4:
            account_value = st.number_input(
                f"Account Value ({value_currency})",
                min_value=0.0,
                max_value=1e12,
                value=0.0,
                step=0.01,
                format="%.2f",
                help=f"Enter the account value in {value_currency}"
            )
        
        # Show conversion preview
        if account_value > 0 and value_currency != 'GBP':
            converted_value = convert_currency(account_value, value_currency, 'GBP')
            if converted_value is not None:
                st.info(f"💱 **Conversion Preview**: {format_currency(account_value, value_currency)} = {format_currency(converted_value, 'GBP')}")
            else:
                st.warning("⚠️ Could not convert currency. Please check your internet connection or try again later.")
        
        submit_value = st.form_submit_button("Add/Update Account Value")
        if submit_value:
            try:
                # Convert to GBP if needed
                final_value = account_value
                if value_currency != 'GBP':
                    converted_value = convert_currency(account_value, value_currency, 'GBP')
                    if converted_value is not None:
                        final_value = converted_value
                        st.info(f"✅ Converted {format_currency(account_value, value_currency)} to {format_currency(final_value, 'GBP')} and saved to database.")
                    else:
                        st.error("❌ Currency conversion failed. Please try again or use GBP.")
                        st.stop()
                
                db_handler.save_account_value(selected_account["id"], date.strftime("%Y-%m-%d"), final_value, user_id)
                st.success(f"Account {account} value for {date} saved successfully!")
                _reset_account_values_editor()
                # Refresh the page to show the new data
                st.rerun()
            except Exception as e:
                st.error(f"Error saving account value: {str(e)}")
    
    st.divider()
    
    # Remove Entries Section
    st.subheader("Remove Entries")
    with st.form("remove_entries_form"):
        delete_date = st.date_input("Select Date to Remove")
        submit_delete = st.form_submit_button("Remove All Entries for Date")
        if submit_delete:
            db_handler.delete_entries_by_date(delete_date.strftime("%Y-%m-%d"), user_id)
            _reset_account_values_editor()
            st.success(f"All entries for {delete_date} have been removed.")
    
    st.divider()
    
    # Account Value Records
    st.subheader("Account Value Records")
    if save_msg := st.session_state.pop("account_values_save_msg", None):
        st.success(save_msg)
    if save_error := st.session_state.pop("account_values_save_error", None):
        st.error(f"Error updating values: {save_error}")
    account_data = db_handler.load_account_data(user_id)
    
    if not account_data.empty:
        account_data = account_data.reset_index(drop=True)
        editor_base = st.session_state.get("account_values_editor_base")
        saved_values = st.session_state.get("account_values_saved")
        editor_key = (
            f"account_values_editor_{int(st.session_state.get('account_values_editor_gen', 0))}"
        )
        if not reuse_account_value_editor_snapshot(
            editor_base,
            saved_values,
            account_data,
            editor_mounted=editor_key in st.session_state,
        ):
            st.session_state.account_values_editor_base = account_data.copy()
            st.session_state.account_values_saved = account_data.copy()
            editor_base = st.session_state.account_values_editor_base
        # Keep the editor input stable after value-only saves. Reloading the
        # dataframe changes this Streamlit version's widget id and drops the
        # next cell the user has already started typing.
        st.data_editor(
            editor_base,
            num_rows="fixed",
            column_config={
                "value": st.column_config.NumberColumn(
                    "Value",
                    help="Edit the account value",
                    min_value=0,
                    max_value=1e12,  # Set a reasonable maximum
                    format="%.2f",
                    step=0.01,  # Allow finer control
                    default=0.00
                ),
                "date": st.column_config.DateColumn(
                    "Date",
                    help="Date of the entry"
                ),
                "account_name": st.column_config.TextColumn(
                    "Account",
                    help="Account name"
                ),
                "category_name": st.column_config.TextColumn(
                    "Category",
                    help="Category name"
                )
            },
            disabled=["date", "account_name", "category_name"],
            hide_index=True,
            key=editor_key,
            on_change=_persist_account_value_editor_changes,
            kwargs={"user_id": user_id},
        )
    else:
        st.info("No account data to display. Add some records!")

# Analytics Tab
with tabs[3]:
    if not account_data.empty:
        # Category Trends
        st.subheader("Category Trends")
        fig_category = px.line(title="Category Trends Over Time")
        for category in st.session_state.categories:
            category_name = category["name"]
            category_accounts = [acc["name"] for acc in st.session_state.accounts if acc["category_name"] == category_name]
            
            if category_accounts:
                category_df = account_data[account_data["account_name"].isin(category_accounts)]
                
                if not category_df.empty:
                    category_df = category_df.groupby("date")["value"].sum().reset_index()
                    category_df["date"] = pd.to_datetime(category_df["date"])
                    
                    fig_category.add_scatter(
                        x=category_df["date"],
                        y=category_df["value"],
                        mode="lines+markers",
                        name=category_name,
                    )
        
        fig_category.update_layout(
            xaxis_title="Date",
            yaxis_title="Value (GBP £)",
            hovermode="x unified"
        )
        st.plotly_chart(fig_category, use_container_width=True)

        # Account Trends — each account is its own line, unless the user
        # combines chosen accounts into a session-only custom group.
        st.subheader("Account Trends")
        st.caption(
            "Each account is its own line. Add a custom group to combine chosen accounts into one line for this session. Groups are not saved."
        )

        accounts = st.session_state.accounts
        account_names = list(dict.fromkeys(acc["name"] for acc in accounts))
        name_to_id = {acc["name"]: acc["id"] for acc in accounts}
        custom_groups = normalize_custom_groups(st.session_state.analytics_custom_groups, accounts)
        st.session_state.analytics_custom_groups = custom_groups

        with st.expander("Add a custom group"):
            with st.form("add_analytics_custom_group"):
                group_name = st.text_input("Group name")
                group_accounts = st.multiselect(
                    "Accounts",
                    options=account_names,
                    disabled=not account_names,
                )
                add_group = st.form_submit_button("Add group")
            if add_group:
                cleaned_name = group_name.strip()
                selected_ids = []
                for selected_name in group_accounts:
                    account_id = name_to_id.get(selected_name)
                    if account_id is not None and account_id not in selected_ids:
                        selected_ids.append(account_id)
                name_error = custom_group_name_error(
                    cleaned_name,
                    [group["name"] for group in custom_groups],
                    account_names,
                )
                if name_error:
                    st.warning(name_error)
                elif not selected_ids:
                    st.warning("Select at least one account.")
                else:
                    custom_groups.append({"name": cleaned_name, "account_ids": selected_ids})
                    st.success(f"Added group '{cleaned_name}'.")

        group_series = custom_group_members(custom_groups, accounts)
        grouped_names = {name for _, members in group_series for name in members}

        remove_index = None
        for index, (group_name, members) in enumerate(group_series):
            label = ", ".join(members) if members else "no current accounts"
            group_col, remove_col = st.columns([5, 1])
            group_col.text(f"{group_name} — {label}")
            if remove_col.button("Remove", key=f"remove_analytics_group_{index}_{group_name}"):
                remove_index = index
        if remove_index is not None:
            custom_groups.pop(remove_index)
            st.rerun()

        fig_account = px.line(title="Account Trends Over Time")
        for group_name, members in group_series:
            if not members:
                continue
            group_df = account_data[account_data["account_name"].isin(members)]
            if group_df.empty:
                continue
            group_df = group_df.groupby("date")["value"].sum().reset_index()
            group_df["date"] = pd.to_datetime(group_df["date"])
            fig_account.add_scatter(
                x=group_df["date"],
                y=group_df["value"],
                mode="lines+markers",
                name=group_name,
            )
        for account in accounts:
            account_name = account["name"]
            if account_name in grouped_names:
                continue
            account_df = account_data[account_data["account_name"] == account_name]
            if account_df.empty:
                continue
            account_df = account_df.sort_values("date")
            account_df["date"] = pd.to_datetime(account_df["date"])
            fig_account.add_scatter(
                x=account_df["date"],
                y=account_df["value"],
                mode="lines+markers",
                name=account_name,
            )
        fig_account.update_layout(
            xaxis_title="Date",
            yaxis_title="Value (GBP £)",
            hovermode="x unified"
        )
        st.plotly_chart(fig_account, use_container_width=True)
        
        # Historical Distribution Analysis
        st.subheader("Historical Distribution Analysis")
        available_dates = sorted(account_data["date"].unique(), reverse=True)
        selected_date = st.selectbox("Select Date for Distribution Analysis", available_dates)
        
        selected_date_data = account_data[account_data["date"] == selected_date]
        
        col1, col2 = st.columns(2)
        
        with col1:
            category_totals = selected_date_data.groupby("category_name")["value"].sum()
            if not category_totals.empty:
                fig_category_pie = px.pie(
                    values=category_totals.values,
                    names=category_totals.index,
                    title=f"Category Distribution as of {selected_date}"
                )
                st.plotly_chart(fig_category_pie, use_container_width=True)
            else:
                st.info("No category data available for the selected date.")
        
        with col2:
            account_totals = selected_date_data.groupby("account_name")["value"].sum()
            if not account_totals.empty:
                fig_account_pie = px.pie(
                    values=account_totals.values,
                    names=account_totals.index,
                    title=f"Account Distribution as of {selected_date}"
                )
                st.plotly_chart(fig_account_pie, use_container_width=True)
            else:
                st.info("No account data available for the selected date.")
    else:
        st.info("No data available for analysis. Add some records to see insights!")

