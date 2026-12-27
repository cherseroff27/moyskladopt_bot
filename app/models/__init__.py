"""Все ORM-модели: единая регистрация metadata для приложения и Alembic."""
from app.models.client import Client
from app.models.product_classification import (
    ClassificationBusinessType, ClassificationProduct, ProductClassificationState,
    ProductBusinessAssignment, ProductClassificationHistory,
)
from app.models.personal_stock_preference import PersonalStockPreference
from app.models.purchase_history import PurchaseHistoryLine, PurchaseHistorySyncState
from app.models.registration_decision import RegistrationDecision
from app.models.stock import StockEvent, StockItem, StockSyncState
from app.models.stock_arrival import (
    StockArrivalDocument, StockArrivalEvent, StockArrivalItem,
    StockArrivalNotificationStart, StockArrivalRestockWindow,
)
from app.models.stock_notification import StockNotification
from app.models.stock_subscription import StockSubscription
from app.models.stock_unit import StockUnit
from app.models.stock_warehouse import (
    WarehouseStockEvent, WarehouseStockItem, WarehouseStockSyncState,
)
from app.models.supply_request import SupplyRequest, SupplyRequestHistory

__all__ = [
    "ClassificationBusinessType", "ClassificationProduct", "ProductClassificationState",
    "ProductBusinessAssignment", "ProductClassificationHistory",
    "Client", "PersonalStockPreference", "PurchaseHistoryLine", "PurchaseHistorySyncState",
    "RegistrationDecision", "StockEvent", "StockItem", "StockSyncState",
    "StockArrivalDocument", "StockArrivalEvent", "StockArrivalItem",
    "StockArrivalNotificationStart", "StockArrivalRestockWindow",
    "StockNotification", "StockSubscription", "StockUnit",
    "WarehouseStockEvent", "WarehouseStockItem", "WarehouseStockSyncState",
    "SupplyRequest", "SupplyRequestHistory",
]
