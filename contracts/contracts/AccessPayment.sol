// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.38;

import {AccessControl} from "@openzeppelin/contracts/access/AccessControl.sol";
import {Pausable} from "@openzeppelin/contracts/utils/Pausable.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {IImageRegistry} from "./interfaces/IImageRegistry.sol";

/// @title AccessPayment
/// @notice Manages image sale terms, access permissions, ETH payments, and owner withdrawals.
/// @dev Relies on IImageRegistry as the single source of truth for ownership and image status.
contract AccessPayment is AccessControl, Pausable, ReentrancyGuard {
    /// @notice Role authorized to trigger emergency pause and unpause.
    bytes32 public constant PAUSER_ROLE = keccak256("PAUSER_ROLE");

    /// @notice Sale configuration for an image.
    struct SaleTerms {
        uint128 priceWei;
        bool enabled;
    }

    /// @notice Immutable reference to the image registry contract.
    IImageRegistry public immutable imageRegistry;

    mapping(uint256 => SaleTerms) private _saleTerms;
    mapping(uint256 => mapping(address => bool)) private _access;
    mapping(address => uint256) private _balances;

    /// @notice Emitted when an image owner updates sale terms.
    /// @param imageId Target image identifier.
    /// @param priceWei Sale price in wei.
    /// @param enabled Whether paid purchases are enabled.
    event SaleChanged(uint256 indexed imageId, uint128 priceWei, bool enabled);

    /// @notice Emitted when an image owner grants free access to a user.
    /// @param imageId Target image identifier.
    /// @param user Recipient address granted access.
    event AccessGranted(uint256 indexed imageId, address indexed user);

    /// @notice Emitted when an image owner revokes a user's access.
    /// @param imageId Target image identifier.
    /// @param user Address whose access was revoked.
    event AccessRevoked(uint256 indexed imageId, address indexed user);

    /// @notice Emitted when a user purchases access to an image.
    /// @param imageId Target image identifier.
    /// @param buyer Address that paid for access.
    /// @param owner Image owner credited with the payment.
    /// @param priceWei Exact amount paid in wei.
    event AccessPurchased(
        uint256 indexed imageId,
        address indexed buyer,
        address indexed owner,
        uint256 priceWei
    );

    /// @notice Emitted when an owner withdraws accumulated funds.
    /// @param owner Address withdrawing funds.
    /// @param amountWei Amount transferred in wei.
    event FundsWithdrawn(address indexed owner, uint256 amountWei);

    /// @notice Thrown when a zero address is provided for a required dependency or role.
    error InvalidAddress();

    /// @notice Thrown when the target image does not exist in ImageRegistry.
    /// @param imageId Unregistered image identifier.
    error ImageNotFound(uint256 imageId);

    /// @notice Thrown when the image is not currently active or ImageRegistry is paused.
    /// @param imageId Target image identifier.
    error ImageNotActive(uint256 imageId);

    /// @notice Thrown when a caller other than the image owner invokes an owner-only action.
    /// @param imageId Target image identifier.
    /// @param caller Unauthorized caller address.
    error NotOwner(uint256 imageId, address caller);

    /// @notice Thrown when input parameters violate contract preconditions.
    error InvalidParameters();

    /// @notice Thrown when attempting to purchase access while sale is disabled.
    /// @param imageId Target image identifier.
    error SaleDisabled(uint256 imageId);

    /// @notice Thrown when msg.value does not match the current sale price.
    /// @param expectedWei Current sale price in wei.
    /// @param actualWei Supplied msg.value in wei.
    error WrongPayment(uint256 expectedWei, uint256 actualWei);

    /// @notice Thrown when the user already has access or owns the image.
    /// @param imageId Target image identifier.
    /// @param user Address that already has access.
    error AlreadyHasAccess(uint256 imageId, address user);

    /// @notice Thrown when attempting to revoke access that is not currently granted.
    /// @param imageId Target image identifier.
    /// @param user Address without a stored access grant.
    error AccessNotGranted(uint256 imageId, address user);

    /// @notice Thrown when a purchase transaction executes after its caller-specified deadline.
    /// @param deadline Maximum allowed block timestamp.
    /// @param currentTimestamp Actual block timestamp.
    error DeadlineExpired(uint64 deadline, uint64 currentTimestamp);

    /// @notice Thrown when a withdrawal request exceeds the caller's available balance.
    /// @param availableWei Caller's current withdrawable balance in wei.
    /// @param requestedWei Requested withdrawal amount in wei.
    error InsufficientBalance(uint256 availableWei, uint256 requestedWei);

    /// @notice Thrown when the external ETH transfer in withdraw fails.
    error TransferFailed();

    modifier onlyImageOwner(uint256 imageId) {
        // ownerOf reverts with ImageNotFound(imageId) if unregistered, avoiding a separate exists() call.
        if (imageRegistry.ownerOf(imageId) != msg.sender) {
            revert NotOwner(imageId, msg.sender);
        }
        _;
    }

    /// @notice Deploys AccessPayment linked to an ImageRegistry and assigns roles.
    /// @param registry Address of the deployed ImageRegistry contract.
    /// @param admin Address granted DEFAULT_ADMIN_ROLE.
    /// @param pauser Address granted PAUSER_ROLE.
    constructor(address registry, address admin, address pauser) {
        if (registry == address(0) || admin == address(0) || pauser == address(0)) {
            revert InvalidAddress();
        }
        imageRegistry = IImageRegistry(registry);
        _grantRole(DEFAULT_ADMIN_ROLE, admin);
        _grantRole(PAUSER_ROLE, pauser);
    }

    /// @notice Sets or updates the sale price and enabled state for an active image.
    /// @dev Restricted to the image owner; enabled sales require a positive price.
    /// @param imageId Identifier of the image.
    /// @param priceWei Access price in wei.
    /// @param enabled Whether purchasing access is enabled.
    function setSale(
        uint256 imageId,
        uint128 priceWei,
        bool enabled
    ) external whenNotPaused onlyImageOwner(imageId) {
        if (!imageRegistry.isImageActive(imageId)) {
            revert ImageNotActive(imageId);
        }
        if (enabled && priceWei == 0) {
            revert InvalidParameters();
        }

        SaleTerms storage sale = _saleTerms[imageId];
        sale.priceWei = priceWei;
        sale.enabled = enabled;
        emit SaleChanged(imageId, priceWei, enabled);
    }

    /// @notice Grants access to an active image without payment until explicitly revoked.
    /// @dev Restricted to the image owner; cannot target zero address or the owner.
    /// @param imageId Identifier of the image.
    /// @param user Recipient address granted access.
    function grantAccess(
        uint256 imageId,
        address user
    ) external whenNotPaused onlyImageOwner(imageId) {
        if (!imageRegistry.isImageActive(imageId)) {
            revert ImageNotActive(imageId);
        }
        if (user == address(0) || user == msg.sender) {
            revert InvalidParameters();
        }
        if (_access[imageId][user]) {
            revert AlreadyHasAccess(imageId, user);
        }

        _access[imageId][user] = true;
        emit AccessGranted(imageId, user);
    }

    /// @notice Revokes a previously granted or purchased access permission.
    /// @dev Remains available during emergency pause and when the image is Suspended.
    ///      Does not trigger an automatic refund (documented prototype limitation).
    /// @param imageId Identifier of the image.
    /// @param user Address whose access permission is revoked.
    function revokeAccess(uint256 imageId, address user) external onlyImageOwner(imageId) {
        if (user == address(0)) {
            revert InvalidParameters();
        }
        if (!_access[imageId][user]) {
            revert AccessNotGranted(imageId, user);
        }

        _access[imageId][user] = false;
        emit AccessRevoked(imageId, user);
    }

    /// @notice Purchases access to an active image at its exact current price before deadline.
    /// @dev Deadline restricts only transaction execution time; granted access persists until revoked.
    ///      Payment is credited to the owner's internal pull-payment balance.
    /// @param imageId Identifier of the image.
    /// @param deadline Inclusive maximum block timestamp for executing the purchase.
    function buyAccess(
        uint256 imageId,
        uint64 deadline
    ) external payable whenNotPaused nonReentrant {
        if (block.timestamp > deadline) {
            revert DeadlineExpired(deadline, uint64(block.timestamp));
        }
        // ownerOf reverts with ImageNotFound(imageId) if unregistered, eliminating a separate exists() call.
        address owner = imageRegistry.ownerOf(imageId);
        if (!imageRegistry.isImageActive(imageId)) {
            revert ImageNotActive(imageId);
        }
        if (msg.sender == owner || _access[imageId][msg.sender]) {
            revert AlreadyHasAccess(imageId, msg.sender);
        }

        SaleTerms memory sale = _saleTerms[imageId];
        if (!sale.enabled) {
            revert SaleDisabled(imageId);
        }
        if (msg.value != sale.priceWei) {
            revert WrongPayment(sale.priceWei, msg.value);
        }

        _access[imageId][msg.sender] = true;
        _balances[owner] += msg.value;

        emit AccessPurchased(imageId, msg.sender, owner, msg.value);
    }

    /// @notice Withdraws a partial or full amount from the caller's accumulated balance.
    /// @dev Follows Checks-Effects-Interactions and is protected by ReentrancyGuard.
    /// @param amountWei Amount in wei to transfer to msg.sender.
    function withdraw(uint256 amountWei) external whenNotPaused nonReentrant {
        if (amountWei == 0) {
            revert InvalidParameters();
        }
        uint256 available = _balances[msg.sender];
        if (available < amountWei) {
            revert InsufficientBalance(available, amountWei);
        }

        // Safe: available >= amountWei is enforced immediately above.
        unchecked {
            _balances[msg.sender] = available - amountWei;
        }
        emit FundsWithdrawn(msg.sender, amountWei);

        (bool ok, ) = payable(msg.sender).call{value: amountWei}("");
        if (!ok) {
            revert TransferFailed();
        }
    }

    /// @notice Checks whether a user currently has valid access to an image.
    /// @dev Fails closed (returns false) if either contract is paused or the image is not Active.
    /// @param imageId Identifier of the image.
    /// @param user Address to check.
    /// @return True if both contracts are unpaused, the image is Active, and user is owner or permitted.
    function hasAccess(uint256 imageId, address user) external view returns (bool) {
        if (user == address(0) || paused() || !imageRegistry.isImageActive(imageId)) {
            return false;
        }
        return user == imageRegistry.ownerOf(imageId) || _access[imageId][user];
    }

    /// @notice Returns the stored sale terms for an image.
    /// @param imageId Identifier of the image.
    /// @return SaleTerms struct containing priceWei and enabled flag.
    function getSale(uint256 imageId) external view returns (SaleTerms memory) {
        return _saleTerms[imageId];
    }

    /// @notice Returns the withdrawable ETH balance recorded for an account.
    /// @param account Address to query.
    /// @return Withdrawable balance in wei.
    function balanceOf(address account) external view returns (uint256) {
        return _balances[account];
    }

    /// @notice Pauses sale configuration, granting, purchasing, and withdrawals in an emergency.
    /// @dev Restricted to PAUSER_ROLE; revokeAccess remains available during pause.
    function pause() external onlyRole(PAUSER_ROLE) {
        _pause();
    }

    /// @notice Resumes normal contract operations after an emergency pause.
    /// @dev Restricted to PAUSER_ROLE.
    function unpause() external onlyRole(PAUSER_ROLE) {
        _unpause();
    }
}
