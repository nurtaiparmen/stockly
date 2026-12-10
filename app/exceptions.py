"""Domain exceptions raised by services and mapped to HTTP responses in one place."""


class DomainError(Exception):
    """Base class for business-rule errors."""

    status_code: int = 400
    code: str = "domain_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotFoundError(DomainError):
    status_code = 404
    code = "not_found"


class ConflictError(DomainError):
    """The request is valid but conflicts with current state (e.g. insufficient stock)."""

    status_code = 409
    code = "conflict"


class BusinessRuleError(DomainError):
    """The request breaks a business rule (e.g. selling an expired batch)."""

    status_code = 422
    code = "business_rule_violation"


class DuplicateCategoryNameError(ConflictError):
    pass


class DuplicateSkuError(ConflictError):
    pass


class DuplicateBarcodeError(ConflictError):
    pass


class UnknownCategoryError(BusinessRuleError):
    """A product refers to a category that does not exist."""


class UnknownProductError(BusinessRuleError):
    """A batch refers to a product that does not exist."""


class InactiveProductError(BusinessRuleError):
    """Stock cannot be received for a deactivated product."""


class InvalidBatchDatesError(BusinessRuleError):
    """The expiration date is earlier than the received date."""


class InsufficientStockError(ConflictError):
    """Not enough (non-expired) stock on hand for a sale or write-off."""

    code = "insufficient_stock"


class BatchNotExpiredError(BusinessRuleError):
    """A write-off with reason "expired" was requested for a batch that is not expired yet."""

    code = "batch_not_expired"


class PriceBelowCostError(BusinessRuleError):
    """A new price is below the unit cost of the earliest sellable batch and was not confirmed."""

    code = "price_below_cost"


class SuggestionChangedError(ConflictError):
    """The price suggestion being applied is no longer the current suggestion."""

    code = "suggestion_changed"


class NoPriceChangeSuggestedError(ConflictError):
    """There is no price change to apply: the current suggestion is to keep the price."""

    code = "no_price_change"


class StoreNotFoundError(NotFoundError):
    """The requested store does not exist."""

    code = "store_not_found"


class DuplicateStoreError(ConflictError):
    """A store with the same name at the same address already exists."""

    code = "duplicate_store"


class InvalidStoreIdError(BusinessRuleError):
    """The X-Store-Id header is not a valid store id."""

    code = "invalid_store_id"


class DuplicateStoreLoginError(ConflictError):
    """Another store already signs in with this login."""

    code = "duplicate_store_login"


class StoreAccessDeniedError(DomainError):
    """The signed-in store asked for another store, or for something only the owner may do."""

    status_code = 403
    code = "store_forbidden"
