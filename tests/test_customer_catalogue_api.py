from __future__ import annotations

import sys
import types
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.models import (
    CustomerProduct,
    CustomerQuote,
    CustomerSellingPrice,
    ProductFamily,
    Provider,
    ProviderProductVariant,
    User,
    Admin,
)
from app.repositories.catalogue_repository import CatalogueRepository
from app.routes.customer_catalogue_routes import get_customer_catalogue_session, router
from app.services.catalogue_service import CustomerSellingPriceService
from app.services.customer_catalogue_service import CustomerCatalogueService
from app.schemas.customer_catalogue_schema import QuoteCreateRequest


@pytest_asyncio.fixture
async def customer_catalogue_client():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def attach_test_identity(request, call_next):
        identity_type = request.headers.get("x-test-identity")
        user_id = request.headers.get("x-test-user-id")
        if identity_type is not None:
            request.state.auth_user = SimpleNamespace(identity_type=identity_type, user_id=user_id)
        return await call_next(request)

    async def test_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_customer_catalogue_session] = test_session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        yield client, factory
    await engine.dispose()


async def _seed_product(
    factory,
    *,
    family_code: str = "data",
    service_mode: str = "fixed_package",
    product_currency: str | None = "NGN",
    denomination: Decimal | None = Decimal("1000"),
    card_format: str | None = None,
    card_country: str | None = None,
    price_method: str = "fixed_amount",
    price_amount: Decimal = Decimal("650.00"),
    fixed_fee: Decimal | None = None,
    percentage: Decimal | None = None,
    price_currency: str = "NGN",
    available: bool = True,
    include_variant: bool = True,
    display_metadata: str | None = None,
) -> tuple:
    async with factory() as session:
        customer = User(email=f"customer-{uuid4().hex}@example.test", status="active", is_active=True)
        admin = Admin(
            email=f"admin-{uuid4().hex}@example.test",
            username=f"admin-{uuid4().hex}",
            role="admin",
            status="active",
            is_active=True,
        )
        family = ProductFamily(code=family_code, name=family_code.title(), is_active=True)
        provider = Provider(
            code=f"provider-{uuid4().hex[:12]}",
            name=f"Provider {uuid4().hex[:12]}",
            category=family_code,
            is_active=True,
            status="active",
        )
        product = CustomerProduct(
            family=family,
            code=f"product-{uuid4().hex[:12]}",
            name="Configured product",
            description="Customer-facing description",
            currency=product_currency,
            service_mode=service_mode,
            is_active=True,
            denomination=denomination,
            card_format=card_format,
            card_country=card_country,
            display_metadata=display_metadata,
        )
        session.add_all([customer, admin, provider, family, product])
        await session.flush()
        price = CustomerSellingPrice(
            product_id=product.id,
            currency=price_currency,
            pricing_method=price_method,
            fixed_amount=price_amount if price_method == "fixed_amount" else None,
            fixed_fee=fixed_fee if price_method == "fixed_fee" else None,
            percentage=percentage if price_method == "percentage_markup" else None,
            rate=Decimal("750") if price_method == "giftcard_rate" else None,
            effective_from=datetime.now(timezone.utc) - timedelta(minutes=5),
            effective_until=None,
            is_active=True,
            revision=1,
            created_by=admin.id,
            updated_by=admin.id,
        )
        session.add(price)
        if include_variant:
            service_identifier = f"service-{uuid4().hex[:8]}"
            package_identifier = f"package-{uuid4().hex[:8]}"
            if family_code in {"data", "tv"}:
                package_identifier = f"{service_identifier}:{package_identifier}"
            session.add(
                ProviderProductVariant(
                    product_id=product.id,
                    provider_id=provider.id,
                    provider_package_identifier=package_identifier,
                    provider_service_identifier=service_identifier,
                    provider_network_identifier=f"network-{uuid4().hex[:8]}",
                    provider_category_metadata='{"apiKey":"provider-secret"}',
                    is_available=available,
                    sync_status="succeeded",
                )
            )
        await session.commit()
        return customer.id, product.id, family.id


def _customer_headers(customer_id) -> dict[str, str]:
    return {
        "x-test-identity": "user",
        "x-test-user-id": str(customer_id),
    }


def test_customer_quote_model_and_migration_are_registered():
    import ast
    from pathlib import Path

    backend = Path(__file__).resolve().parents[1]
    models_init = (backend / "app" / "models" / "__init__.py").read_text(encoding="utf-8")
    migration_path = backend / "migrations" / "versions" / "scal016_customer_quotes.py"

    assert "app/models/init.py" not in models_init
    assert "CustomerQuote" in models_init
    assert "customer_quotes" in set(Base.metadata.tables)

    tree = ast.parse(migration_path.read_text(encoding="utf-8"))
    assignments = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
        ):
            assignments[node.targets[0].id] = node.value.value
    assert assignments["revision"] == "scal016_customer_quotes"
    assert assignments["down_revision"] == "scal015_catalogue_pricing_trigger_revision_fix"

    migrations = list((backend / "migrations" / "versions").glob("*.py"))
    revisions = []
    for path in migrations:
        if not path.name.startswith("scal"):
            continue
        parsed = ast.parse(path.read_text(encoding="utf-8"))
        for node in parsed.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "revision"
                and isinstance(node.value, ast.Constant)
            ):
                revisions.append(node.value.value)
    assert revisions.count("scal016_customer_quotes") == 1


def test_scal016_and_scal017_downgrade_guards_preserve_history():
    import ast
    from pathlib import Path

    backend = Path(__file__).resolve().parents[1]
    for revision_name, protected_text in (
        ("scal016_customer_quotes", "customer_quotes"),
        ("scal017_catalogue_sync_provider_identity", "provider_code_snapshot"),
    ):
        migration_path = backend / "migrations" / "versions" / f"{revision_name}.py"
        migration_source = migration_path.read_text(encoding="utf-8")
        tree = ast.parse(migration_source)
        downgrade = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "downgrade"
        )
        first = downgrade.body[0]
        assert isinstance(first, ast.Expr)
        assert isinstance(first.value, ast.Call)
        assert isinstance(first.value.func, ast.Name)
        assert first.value.func.id in {
            "_guard_quotes_before_downgrade",
            "_guard_sync_identity_before_downgrade",
        }
        assert protected_text in migration_source
        assert "downgrade refused" in migration_source


def test_scal018_migration_documents_irreversible_history_downgrade():
    import ast
    from pathlib import Path

    backend = Path(__file__).resolve().parents[1]
    migration_path = backend / "migrations" / "versions" / "scal018_provider_discovery_cost_evidence.py"
    migration_source = migration_path.read_text(encoding="utf-8")
    tree = ast.parse(migration_source)
    assignments = {
        node.targets[0].id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
    }
    assert assignments["revision"] == "scal018_provider_discovery_cost_evidence"
    assert assignments["down_revision"] == "scal017_catalogue_sync_provider_identity"
    assert "permanently deleted" in (ast.get_docstring(tree) or "")
    assert "refuses to proceed" in (ast.get_docstring(tree) or "")

    downgrade = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "downgrade"
    )
    first_statement = downgrade.body[0]
    assert (
        isinstance(first_statement, ast.Expr)
        and isinstance(first_statement.value, ast.Call)
        and isinstance(first_statement.value.func, ast.Name)
        and first_statement.value.func.id == "_guard_history_before_downgrade"
    )
    assert "provider_product_discoveries" in migration_source
    assert "catalogue_mapping_events" in migration_source
    assert "provider_product_cost_observations" in migration_source
    assert '("customer_quotes", "1 = 1")' in migration_source
    assert "catalogue_origin <> 'legacy_unclassified'" in migration_source
    assert "failure_code IS NOT NULL" in migration_source
    called_operations = {
        node.func.attr
        for node in ast.walk(downgrade)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert {"drop_table", "drop_column", "drop_index"} <= called_operations

    revisions: dict[str, str | None] = {}
    revision_ids: list[str] = []
    for path in (backend / "migrations" / "versions").glob("*.py"):
        parsed = ast.parse(path.read_text(encoding="utf-8"))
        values = {}
        for node in parsed.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in {"revision", "down_revision"}
            ):
                values[node.targets[0].id] = ast.literal_eval(node.value)
        if isinstance(values.get("revision"), str):
            revision_ids.append(values["revision"])
            revisions[values["revision"]] = values.get("down_revision")
    assert len(revision_ids) == len(set(revision_ids))
    assert all(parent in revisions for parent in revisions.values() if parent is not None)
    parents = {parent for parent in revisions.values() if parent is not None}
    heads = [revision for revision in revisions if revision not in parents]
    assert heads == ["scal021_provider_connection_checks"]
    assert revisions["scal021_provider_connection_checks"] == "scal020_verified_provider_cost_evidence"


@pytest.mark.asyncio
async def test_catalogue_routes_require_a_customer_identity(customer_catalogue_client):
    client, _ = customer_catalogue_client

    unauthenticated = await client.get("/catalogue/families")
    admin = await client.get(
        "/catalogue/families",
        headers={"x-test-identity": "admin", "x-test-user-id": str(uuid4())},
    )

    assert unauthenticated.status_code == 401
    assert admin.status_code == 403


@pytest.mark.asyncio
async def test_public_catalogue_filters_inactive_records_and_omits_internal_metadata(
    customer_catalogue_client,
):
    client, factory = customer_catalogue_client
    customer_id, product_id, family_id = await _seed_product(
        factory,
        display_metadata='{"apiKey":"must-not-leak","description":"Visible description"}',
    )
    async with factory() as session:
        inactive_family = ProductFamily(code="hidden", name="Hidden", is_active=False)
        empty_family = ProductFamily(code="empty", name="Empty", is_active=True)
        session.add_all([inactive_family, empty_family])
        await session.flush()
        session.add(
            CustomerProduct(
                family_id=inactive_family.id,
                code="hidden-product",
                name="Hidden product",
                service_mode="fixed_package",
                is_active=True,
            )
        )
        session.add(
            CustomerProduct(
                family_id=family_id,
                code="inactive-product",
                name="Inactive product",
                service_mode="fixed_package",
                is_active=False,
            )
        )
        await session.commit()

    headers = _customer_headers(customer_id)
    families = await client.get("/catalogue/families", headers=headers)
    products = await client.get("/catalogue/products?family_code=data", headers=headers)
    detail = await client.get(f"/catalogue/products/{product_id}", headers=headers)
    product_data = products.json()["items"][0]

    assert families.status_code == products.status_code == detail.status_code == 200
    assert families.json()["total"] == 2
    family_counts = {item["code"]: item["product_count"] for item in families.json()["items"]}
    assert family_counts == {"data": 1, "empty": 0}
    assert products.json()["total"] == 1
    assert product_data["availability"] == "available"
    assert product_data["description"] == "Customer-facing description"
    assert "display_metadata" not in product_data
    assert "provider_category_metadata" not in product_data
    assert "must-not-leak" not in products.text


@pytest.mark.asyncio
async def test_quote_uses_effective_customer_price_and_is_idempotent_and_owner_scoped(
    customer_catalogue_client,
):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(factory)
    payload = {"product_id": str(product_id), "currency": "ngn"}
    headers = {**_customer_headers(customer_id), "Idempotency-Key": "quote-attempt-01"}

    created = await client.post("/catalogue/quotes", json=payload, headers=headers)
    replay = await client.post("/catalogue/quotes", json=payload, headers=headers)
    conflict = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(product_id), "currency": "USD"},
        headers=headers,
    )

    assert created.status_code == 201
    quote = created.json()
    assert Decimal(quote["amount"]) == Decimal("650.00")
    assert quote["currency"] == "NGN"
    assert quote["status"] == "active"
    assert quote["price_revision"] == 1
    assert Decimal(str((datetime.fromisoformat(quote["expires_at"]) - datetime.fromisoformat(quote["created_at"])).total_seconds())) == Decimal("1800")
    assert replay.status_code == 200
    assert replay.json()["reference"] == quote["reference"]
    assert conflict.status_code == 409

    async with factory() as session:
        result = await session.execute(
            select(CustomerSellingPrice).where(CustomerSellingPrice.product_id == product_id)
        )
        original_price = result.scalar_one()
        admin_id = original_price.created_by
        await session.commit()
        pricing_service = CustomerSellingPriceService(session, CatalogueRepository(session))
        await pricing_service.create_price(
            admin_id=admin_id,
            product_id=product_id,
            currency="NGN",
            pricing_method="fixed_amount",
            fixed_amount=Decimal("700.00"),
            effective_from=datetime.now(timezone.utc) + timedelta(minutes=1),
        )

    owner_read = await client.get(
        f"/catalogue/quotes/{quote['reference']}",
        headers=_customer_headers(customer_id),
    )
    other_customer_id, _, _ = await _seed_product(factory, family_code="other-data")
    other_read = await client.get(
        f"/catalogue/quotes/{quote['reference']}",
        headers=_customer_headers(other_customer_id),
    )
    assert owner_read.status_code == 200
    assert Decimal(owner_read.json()["amount"]) == Decimal("650.00")
    assert owner_read.json()["price_revision"] == 1
    assert other_read.status_code == 404


@pytest.mark.asyncio
async def test_quote_expiration_is_returned_and_persisted(customer_catalogue_client):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(factory)
    headers = {**_customer_headers(customer_id), "Idempotency-Key": "expires-after-thirty"}
    created = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(product_id), "currency": "NGN"},
        headers=headers,
    )
    reference = created.json()["reference"]
    async with factory() as session:
        result = await session.execute(select(CustomerQuote).where(CustomerQuote.reference == reference))
        quote = result.scalar_one()
        now = datetime.now(timezone.utc)
        quote.created_at = now - timedelta(hours=1)
        quote.expires_at = now - timedelta(minutes=30)
        await session.commit()

    replay = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(product_id), "currency": "NGN"},
        headers=headers,
    )
    async with factory() as session:
        persisted_after_replay = await session.scalar(
            select(CustomerQuote).where(CustomerQuote.reference == reference)
        )
    assert replay.status_code == 409
    assert "expired" in replay.json()["detail"].lower()
    assert persisted_after_replay is not None
    assert persisted_after_replay.status == "expired"

    expired = await client.get(
        f"/catalogue/quotes/{reference}",
        headers=_customer_headers(customer_id),
    )
    assert expired.status_code == 200
    assert expired.json()["status"] == "expired"


@pytest.mark.asyncio
async def test_quote_rejects_unconfirmed_unavailable_and_unsupported_products(
    customer_catalogue_client,
):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(factory, available=False)
    headers = {**_customer_headers(customer_id), "Idempotency-Key": "unavailable-product"}
    unavailable = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(product_id), "currency": "NGN"},
        headers=headers,
    )
    no_mapping_customer, no_mapping_product, _ = await _seed_product(
        factory,
        family_code="airtime",
        include_variant=False,
    )
    unknown = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(no_mapping_product), "currency": "NGN"},
        headers={**_customer_headers(no_mapping_customer), "Idempotency-Key": "unknown-product"},
    )
    variable_customer, variable_product, _ = await _seed_product(
        factory,
        family_code="electricity",
        service_mode="amount_based",
    )
    amount_based = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(variable_product), "currency": "NGN"},
        headers={**_customer_headers(variable_customer), "Idempotency-Key": "variable-product"},
    )

    assert unavailable.status_code == 409
    assert unknown.status_code == 409
    assert "not confirmed" in unknown.json()["detail"]
    assert amount_based.status_code == 201
    assert Decimal(amount_based.json()["amount"]) == Decimal("650.00")


@pytest.mark.asyncio
async def test_public_availability_requires_a_successful_provider_sync(customer_catalogue_client):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(factory)
    async with factory() as session:
        variant = await session.scalar(
            select(ProviderProductVariant).where(
                ProviderProductVariant.product_id == product_id
            )
        )
        assert variant is not None
        variant.is_available = True
        variant.sync_status = "unavailable"
        await session.commit()

    product = await client.get(
        f"/catalogue/products/{product_id}",
        headers=_customer_headers(customer_id),
    )
    quote = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(product_id), "currency": "NGN"},
        headers={**_customer_headers(customer_id), "Idempotency-Key": "stale-sync-status"},
    )

    assert product.status_code == 200
    assert product.json()["availability"] == "unavailable"
    assert quote.status_code == 409


@pytest.mark.asyncio
async def test_gift_card_products_are_not_quoteable_without_a_customer_buy_provider(
    customer_catalogue_client,
):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(
        factory,
        family_code="gift_cards",
        service_mode="fixed_package",
        product_currency="USD",
        denomination=Decimal("50"),
        card_format="ecode",
        card_country="US",
        price_amount=Decimal("40000.00"),
        price_currency="NGN",
        display_metadata='{"provider_reported_sell_rates":{"USD":{"ecode":{"NGN":800}}}}',
    )
    product_response = await client.get(
        f"/catalogue/products/{product_id}",
        headers=_customer_headers(customer_id),
    )
    response = await client.post(
        "/catalogue/quotes",
        json={
            "product_id": str(product_id),
            "currency": "NGN",
            "face_value": "50",
            "face_value_currency": "usd",
            "card_type": "ecode",
            "country": "US",
        },
        headers={**_customer_headers(customer_id), "Idempotency-Key": "fixed-giftcard"},
    )

    assert product_response.status_code == 200
    assert product_response.json()["availability"] == "unsupported"
    assert response.status_code == 422
    assert "not currently supported" in response.json()["detail"]


@pytest.mark.asyncio
async def test_invalid_product_identifiers_and_missing_current_price_are_rejected(
    customer_catalogue_client,
):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(
        factory,
        price_currency="USD",
    )
    headers = _customer_headers(customer_id)

    malformed_id = await client.get("/catalogue/products/not-a-uuid", headers=headers)
    missing_id = await client.get(f"/catalogue/products/{uuid4()}", headers=headers)
    missing_price = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(product_id), "currency": "NGN"},
        headers={**headers, "Idempotency-Key": "missing-current-price"},
    )

    assert malformed_id.status_code == 422
    assert missing_id.status_code == 404
    assert missing_price.status_code == 409


@pytest.mark.asyncio
async def test_sogo_sell_rates_do_not_make_gift_card_purchase_quoteable(
    customer_catalogue_client,
):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(
        factory,
        family_code="gift_cards",
        service_mode="rate_based",
        product_currency=None,
        denomination=None,
        card_format="ecode",
        card_country="US",
        price_method="giftcard_rate",
    )
    response = await client.post(
        "/catalogue/quotes",
        json={
            "product_id": str(product_id),
            "currency": "NGN",
            "face_value": "100",
            "face_value_currency": "USD",
            "card_type": "ecode",
            "country": "US",
        },
        headers={**_customer_headers(customer_id), "Idempotency-Key": "unsupported-giftcard-rate"},
    )

    assert response.status_code == 422
    assert "not currently supported" in response.json()["detail"]


@pytest.mark.asyncio
async def test_education_products_are_explicitly_unsupported_in_customer_catalogue(
    customer_catalogue_client,
):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(
        factory,
        family_code="education",
    )

    product_response = await client.get(
        f"/catalogue/products/{product_id}",
        headers=_customer_headers(customer_id),
    )
    quote_response = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(product_id), "currency": "NGN"},
        headers={**_customer_headers(customer_id), "Idempotency-Key": "unsupported-education"},
    )

    assert product_response.status_code == 200
    assert product_response.json()["availability"] == "unsupported"
    assert quote_response.status_code == 422
    assert "not currently supported" in quote_response.json()["detail"]


@pytest.mark.asyncio
async def test_fixed_fee_and_percentage_prices_are_rejected_without_creating_quotes(
    customer_catalogue_client,
):
    client, factory = customer_catalogue_client

    for family_code, method, kwargs in (
        ("airtime", "fixed_fee", {"fixed_fee": Decimal("10.00")}),
        ("data", "percentage_markup", {"percentage": Decimal("5.0000")}),
    ):
        customer_id, product_id, _ = await _seed_product(
            factory,
            family_code=family_code,
            price_method=method,
            **kwargs,
        )
        response = await client.post(
            "/catalogue/quotes",
            json={"product_id": str(product_id), "currency": "NGN"},
            headers={
                **_customer_headers(customer_id),
                "Idempotency-Key": f"unsupported-{method}",
            },
        )
        assert response.status_code == 422
        assert "only for fixed-amount" in response.json()["detail"]

    async with factory() as session:
        assert (await session.execute(select(CustomerQuote))).scalars().all() == []


@pytest.mark.asyncio
async def test_database_uniqueness_constraint_prevents_duplicate_customer_quotes(
    customer_catalogue_client,
):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(factory)
    created = await client.post(
        "/catalogue/quotes",
        json={"product_id": str(product_id), "currency": "NGN"},
        headers={
            **_customer_headers(customer_id),
            "Idempotency-Key": "database-unique-key",
        },
    )
    assert created.status_code == 201

    async with factory() as session:
        original = (
            await session.execute(
                select(CustomerQuote).where(
                    CustomerQuote.customer_id == customer_id,
                    CustomerQuote.idempotency_key == "database-unique-key",
                )
            )
        ).scalar_one()
        duplicate = CustomerQuote(
            reference=f"QTE_duplicate_{uuid4().hex}",
            customer_id=original.customer_id,
            product_id=original.product_id,
            selling_price_id=original.selling_price_id,
            product_code=original.product_code,
            product_name=original.product_name,
            family_code=original.family_code,
            family_name=original.family_name,
            currency=original.currency,
            amount=original.amount,
            price_revision=original.price_revision,
            status="active",
            idempotency_key=original.idempotency_key,
            request_fingerprint=original.request_fingerprint,
            created_at=original.created_at,
            expires_at=original.expires_at,
            updated_at=original.updated_at,
        )
        session.add(duplicate)
        with pytest.raises(IntegrityError):
            await session.flush()

    async with factory() as session:
        quotes = (
            await session.execute(
                select(CustomerQuote).where(
                    CustomerQuote.customer_id == customer_id,
                    CustomerQuote.idempotency_key == "database-unique-key",
                )
            )
        ).scalars().all()
        assert len(quotes) == 1


@pytest.mark.asyncio
async def test_unique_conflict_recovers_the_already_created_quote(
    customer_catalogue_client,
    monkeypatch: pytest.MonkeyPatch,
):
    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(factory)
    payload = QuoteCreateRequest(product_id=product_id, currency="NGN")
    key = "recovered-after-uniqueness-conflict"

    async with factory() as session:
        repository = CatalogueRepository(session)
        service = CustomerCatalogueService(session, repository)

        calls = {"lookups": 0}
        existing = None

        async def lookup(*, customer_id, idempotency_key):
            calls["lookups"] += 1
            if calls["lookups"] == 1:
                return None
            return existing

        async def conflict(quote):
            raise IntegrityError("duplicate quote", {}, Exception("unique constraint"))

        async def lock(**kwargs):
            return None

        monkeypatch.setattr(repository, "lock_customer_quote_scope", lock)
        monkeypatch.setattr(repository, "get_quote_by_idempotency_key", lookup)
        monkeypatch.setattr(repository, "add_quote", conflict)

        now = datetime.now(timezone.utc)
        existing = CustomerQuote(
            reference="QTE_recovered",
            customer_id=customer_id,
            product_id=product_id,
            selling_price_id=(await session.execute(select(CustomerSellingPrice).where(CustomerSellingPrice.product_id == product_id))).scalar_one().id,
            product_code="recovered-product",
            product_name="Recovered Product",
            family_code="data",
            family_name="Data",
            currency="NGN",
            amount=Decimal("650.00"),
            price_revision=1,
            status="active",
            idempotency_key=key,
            request_fingerprint=service._request_fingerprint(payload),
            created_at=now,
            expires_at=now + timedelta(minutes=30),
            updated_at=now,
        )
        await session.commit()

        quote, created = await service.create_quote(
            customer_id=customer_id,
            payload=payload,
            idempotency_key=key,
        )
        assert created is False
        assert quote.reference == "QTE_recovered"
        assert calls["lookups"] == 2


@pytest.mark.asyncio
async def test_real_auth_middleware_customer_claims_and_quote_isolation(
    customer_catalogue_client,
    monkeypatch: pytest.MonkeyPatch,
):
    # Supply test-only configuration before importing modules that instantiate Settings.
    # These values take precedence over .env; no credentials or service URLs are used.
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("JWT_SECRET_KEY", "phase5-test-only-jwt-secret")
    monkeypatch.setenv("JWT_ALGORITHM", "HS256")
    monkeypatch.setenv("JWT_ISSUER", "")
    monkeypatch.setenv("JWT_AUDIENCE", "")
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

    fake_settings_module = types.ModuleType("app.config.settings")
    fake_settings_module.settings = SimpleNamespace(
        app_name="CosmozPay-Test",
        app_version="test",
        app_env="testing",
        log_level="INFO",
        jwt_secret_key=SecretStr("phase5-test-only-jwt-secret"),
        jwt_algorithm="HS256",
        jwt_issuer=None,
        jwt_audience=None,
        access_token_expire_minutes=60,
        refresh_token_expire_days=30,
        public_routes=[],
        redis_url=None,
        redis_cache_ttl=300,
        connection_timeout=1,
        read_timeout=1,
    )
    fake_settings_module.Settings = type("Settings", (), {})
    monkeypatch.setitem(sys.modules, "app.config.settings", fake_settings_module)

    fake_logger_module = types.ModuleType("app.utils.logger")
    fake_logger_module.get_logger = lambda name: __import__("logging").getLogger(name)
    fake_logger_module.log_security_event = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "app.utils.logger", fake_logger_module)

    # Importing now cannot instantiate the real Settings object or read env_file.
    from app.middleware.auth_middleware import AuthMiddleware
    from app.services.auth.session_service import SessionService
    from app.services.auth.token_service import TokenService
    from app.utils.exceptions import AuthenticationException

    client, factory = customer_catalogue_client
    customer_id, product_id, _ = await _seed_product(factory)
    other_customer_id, _, _ = await _seed_product(factory, family_code="other-auth-family")

    admin_id = str(uuid4())
    claims_by_token = {
        "customer-token": {
            "type": "access",
            "session_id": "session-customer",
            "user_id": str(customer_id),
            "sub": str(customer_id),
            "identity_type": "user",
            "role": "customer",
            "email": "customer@example.test",
            "exp": 9999999999,
        },
        "admin-token": {
            "type": "access",
            "session_id": "session-admin",
            "user_id": admin_id,
            "sub": admin_id,
            "identity_type": "admin",
            "role": "admin",
            "email": "admin@example.test",
            "exp": 9999999999,
        },
        "other-customer-token": {
            "type": "access",
            "session_id": "session-other-customer",
            "user_id": str(other_customer_id),
            "sub": str(other_customer_id),
            "identity_type": "user",
            "role": "customer",
            "email": "other-customer@example.test",
            "exp": 9999999999,
        },
    }

    def validate_token(self, token, *, expected_type=None):
        if token not in claims_by_token:
            raise AuthenticationException("Invalid token.", error_code="INVALID_TOKEN")
        return claims_by_token[token]

    async def check_revoked_token(self, *, token, fail_closed=False):
        return False

    async def validate_session(self, *, session_id):
        token = {
            "session-customer": "customer-token",
            "session-admin": "admin-token",
            "session-other-customer": "other-customer-token",
        }[session_id]
        return {"user_id": claims_by_token[token]["user_id"]}

    monkeypatch.setattr(TokenService, "validate_token", validate_token)
    monkeypatch.setattr(TokenService, "check_revoked_token", check_revoked_token)
    monkeypatch.setattr(SessionService, "validate_session", validate_session)

    app = FastAPI()
    app.include_router(router)
    app.add_middleware(AuthMiddleware, public_paths=["/health"])

    async def override_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_customer_catalogue_session] = override_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as authenticated_client:
        unauthenticated = await authenticated_client.get("/catalogue/families")
        assert unauthenticated.status_code == 401

        invalid = await authenticated_client.get(
            "/catalogue/families",
            headers={"Authorization": "Bearer invalid-token"},
        )
        assert invalid.status_code == 401

        customer_access = await authenticated_client.get(
            "/catalogue/families",
            headers={"Authorization": "Bearer customer-token"},
        )
        assert customer_access.status_code == 200

        admin_access = await authenticated_client.post(
            "/catalogue/quotes",
            json={"product_id": str(product_id), "currency": "NGN"},
            headers={
                "Authorization": "Bearer admin-token",
                "Idempotency-Key": "admin-must-not-quote",
            },
        )
        assert admin_access.status_code == 403

        created = await authenticated_client.post(
            "/catalogue/quotes",
            json={"product_id": str(product_id), "currency": "NGN"},
            headers={
                "Authorization": "Bearer customer-token",
                "Idempotency-Key": "real-auth-owner-test",
            },
        )
        assert created.status_code == 201
        reference = created.json()["reference"]

        cross_customer = await authenticated_client.get(
            f"/catalogue/quotes/{reference}",
            headers={
                "Authorization": "Bearer other-customer-token",
                "x-test-identity": "admin",
                "x-test-user-id": str(customer_id),
            },
        )
        assert cross_customer.status_code == 404

        owner_with_spoofed_headers = await authenticated_client.get(
            f"/catalogue/quotes/{reference}",
            headers={
                "Authorization": "Bearer customer-token",
                "x-test-identity": "admin",
                "x-test-user-id": str(other_customer_id),
            },
        )
        assert owner_with_spoofed_headers.status_code == 200
