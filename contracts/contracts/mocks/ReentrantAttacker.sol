// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.38;

import {AccessPayment} from "../AccessPayment.sol";
import {ImageRegistry} from "../ImageRegistry.sol";

/// @title ReentrantAttacker
/// @notice Test-only helper contract for verifying ReentrancyGuard and TransferFailed handling.
contract ReentrantAttacker {
    ImageRegistry public immutable imageRegistry;
    AccessPayment public immutable accessPayment;

    bool public attackEnabled;
    bool public rejectEth;
    uint256 public reentryAmount;
    uint256 public reentryAttempts;
    bool public reentryBlocked;
    bytes4 public lastErrorSelector;

    error EthRejected();

    constructor(address registry, address payment) {
        imageRegistry = ImageRegistry(registry);
        accessPayment = AccessPayment(payment);
    }

    function registerAndEnableSale(
        string calldata cid,
        bytes32 originalHash,
        uint128 priceWei
    ) external returns (uint256 imageId) {
        imageId = imageRegistry.registerImage(cid, originalHash);
        accessPayment.setSale(imageId, priceWei, true);
    }

    function configureAttack(bool enabled, uint256 amountWei) external {
        attackEnabled = enabled;
        reentryAmount = amountWei;
        reentryAttempts = 0;
        reentryBlocked = false;
        lastErrorSelector = bytes4(0);
    }

    function setRejectEth(bool shouldReject) external {
        rejectEth = shouldReject;
    }

    function triggerWithdraw(uint256 amountWei) external {
        accessPayment.withdraw(amountWei);
    }

    receive() external payable {
        if (rejectEth) {
            revert EthRejected();
        }
        if (attackEnabled && reentryAttempts == 0) {
            reentryAttempts += 1;
            try accessPayment.withdraw(reentryAmount) {
                reentryBlocked = false;
            } catch (bytes memory reason) {
                reentryBlocked = true;
                if (reason.length >= 4) {
                    lastErrorSelector = bytes4(reason);
                }
            }
        }
    }
}
