import { expect } from "chai";
import type { Contract } from "ethers";
import { network } from "hardhat";

const SAMPLE_CID = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi";
const SAMPLE_CID_2 = "bafybeihkoviema7g3gxyt6la7vd5ho32ictqbilu3wnlo3rs7ewhnp7lly";

function asSigner(contract: Contract, signer: Parameters<Contract["connect"]>[0]): Contract {
  return contract.connect(signer) as Contract;
}

describe("AccessPayment", function () {
  let connection: Awaited<ReturnType<typeof network.create>>;

  before(async function () {
    connection = await network.create();
  });

  async function deployFixture() {
    const { ethers } = connection;
    const [deployer, admin, pauser, owner, owner2, buyer, otherUser] =
      await ethers.getSigners();

    const registry = await ethers.deployContract("ImageRegistry", [
      admin.address,
      pauser.address,
    ]);
    const payment = await ethers.deployContract("AccessPayment", [
      await registry.getAddress(),
      admin.address,
      pauser.address,
    ]);

    const hash1 = ethers.sha256(ethers.toUtf8Bytes("image-1"));
    const hash2 = ethers.sha256(ethers.toUtf8Bytes("image-2"));
    const price = ethers.parseEther("0.1");

    await asSigner(registry, owner).registerImage(SAMPLE_CID, hash1);
    const imageId = 1n;

    return {
      ethers,
      registry,
      payment,
      deployer,
      admin,
      pauser,
      owner,
      owner2,
      buyer,
      otherUser,
      hash1,
      hash2,
      price,
      imageId,
    };
  }

  async function deployWithSaleFixture() {
    const base = await deployFixture();
    await asSigner(base.payment, base.owner).setSale(base.imageId, base.price, true);
    return base;
  }

  async function futureDeadline(offsetSeconds = 3600): Promise<bigint> {
    const latest = await connection.networkHelpers.time.latest();
    return BigInt(latest + offsetSeconds);
  }

  describe("Deployment and roles (AP-01)", function () {
    it("AP-01a: initializes immutable imageRegistry, roles, and clean initial state", async function () {
      const { registry, payment, deployer, admin, pauser, owner, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      const defaultAdminRole = await payment.DEFAULT_ADMIN_ROLE();
      const pauserRole = await payment.PAUSER_ROLE();

      expect(await payment.imageRegistry()).to.equal(await registry.getAddress());
      expect(await payment.hasRole(defaultAdminRole, admin.address)).to.equal(true);
      expect(await payment.hasRole(pauserRole, pauser.address)).to.equal(true);
      expect(await payment.hasRole(pauserRole, admin.address)).to.equal(false);
      expect(await payment.hasRole(defaultAdminRole, deployer.address)).to.equal(false);
      expect(await payment.paused()).to.equal(false);
      expect(await payment.balanceOf(owner.address)).to.equal(0n);

      const sale = await payment.getSale(imageId);
      expect(sale.priceWei).to.equal(0n);
      expect(sale.enabled).to.equal(false);
    });

    it("AP-01b: reverts with InvalidAddress when registry, admin, or pauser is zero", async function () {
      const { ethers, registry, payment, admin, pauser } =
        await connection.networkHelpers.loadFixture(deployFixture);
      const registryAddr = await registry.getAddress();

      await expect(
        ethers.deployContract("AccessPayment", [
          ethers.ZeroAddress,
          admin.address,
          pauser.address,
        ]),
      ).to.be.revertedWithCustomError(payment, "InvalidAddress");

      await expect(
        ethers.deployContract("AccessPayment", [
          registryAddr,
          ethers.ZeroAddress,
          pauser.address,
        ]),
      ).to.be.revertedWithCustomError(payment, "InvalidAddress");

      await expect(
        ethers.deployContract("AccessPayment", [
          registryAddr,
          admin.address,
          ethers.ZeroAddress,
        ]),
      ).to.be.revertedWithCustomError(payment, "InvalidAddress");
    });
  });

  describe("Sale terms and ownership checks (AP-02, AP-03)", function () {
    it("AP-02: lets the owner set, update, and disable sale without revoking existing permissions", async function () {
      const { ethers, payment, owner, buyer, price, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      await expect(asSigner(payment, owner).setSale(imageId, price, true))
        .to.emit(payment, "SaleChanged")
        .withArgs(imageId, price, true);

      let sale = await payment.getSale(imageId);
      expect(sale.priceWei).to.equal(price);
      expect(sale.enabled).to.equal(true);

      const updatedPrice = ethers.parseEther("0.25");
      await expect(asSigner(payment, owner).setSale(imageId, updatedPrice, true))
        .to.emit(payment, "SaleChanged")
        .withArgs(imageId, updatedPrice, true);

      await asSigner(payment, owner).grantAccess(imageId, buyer.address);

      await expect(asSigner(payment, owner).setSale(imageId, 0n, false))
        .to.emit(payment, "SaleChanged")
        .withArgs(imageId, 0n, false);

      sale = await payment.getSale(imageId);
      expect(sale.enabled).to.equal(false);
      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);
    });

    it("AP-03a: rejects zero price on enabled sale and rejects non-owners including admin and pauser", async function () {
      const { payment, admin, pauser, owner, otherUser, price, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      await expect(
        asSigner(payment, owner).setSale(imageId, 0n, true),
      ).to.be.revertedWithCustomError(payment, "InvalidParameters");

      for (const unauthorized of [otherUser, admin, pauser]) {
        await expect(asSigner(payment, unauthorized).setSale(imageId, price, true))
          .to.be.revertedWithCustomError(payment, "NotOwner")
          .withArgs(imageId, unauthorized.address);
      }

      const sale = await payment.getSale(imageId);
      expect(sale.enabled).to.equal(false);
      expect(sale.priceWei).to.equal(0n);
    });

    it("AP-03b: rejects setSale for non-existent, Suspended, or registry-paused images", async function () {
      const { registry, payment, pauser, owner, price, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      await expect(asSigner(payment, owner).setSale(999n, price, true))
        .to.be.revertedWithCustomError(payment, "ImageNotFound")
        .withArgs(999n);

      await asSigner(registry, owner).suspendImage(imageId);
      await expect(asSigner(payment, owner).setSale(imageId, price, true))
        .to.be.revertedWithCustomError(payment, "ImageNotActive")
        .withArgs(imageId);

      await asSigner(registry, owner).activateImage(imageId);
      await asSigner(registry, pauser).pause();
      await expect(asSigner(payment, owner).setSale(imageId, price, true))
        .to.be.revertedWithCustomError(payment, "ImageNotActive")
        .withArgs(imageId);
    });
  });

  describe("Access permissions (AP-04, AP-05, AP-06, AP-07, AP-14)", function () {
    it("AP-04: grants free access until revoked and denies unauthorized users", async function () {
      const { payment, owner, buyer, otherUser, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);
      expect(await payment.hasAccess(imageId, otherUser.address)).to.equal(false);

      await expect(asSigner(payment, owner).grantAccess(imageId, buyer.address))
        .to.emit(payment, "AccessGranted")
        .withArgs(imageId, buyer.address);

      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);
      expect(await payment.hasAccess(imageId, otherUser.address)).to.equal(false);
    });

    it("AP-05a: rejects zero address, owner self-grant, and repeated grantAccess", async function () {
      const { ethers, payment, owner, buyer, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      await expect(
        asSigner(payment, owner).grantAccess(imageId, ethers.ZeroAddress),
      ).to.be.revertedWithCustomError(payment, "InvalidParameters");

      await expect(
        asSigner(payment, owner).grantAccess(imageId, owner.address),
      ).to.be.revertedWithCustomError(payment, "InvalidParameters");

      await asSigner(payment, owner).grantAccess(imageId, buyer.address);
      await expect(asSigner(payment, owner).grantAccess(imageId, buyer.address))
        .to.be.revertedWithCustomError(payment, "AlreadyHasAccess")
        .withArgs(imageId, buyer.address);
    });

    it("AP-05b: rejects grantAccess from non-owners and for non-existent or Suspended images", async function () {
      const { registry, payment, admin, pauser, owner, buyer, otherUser, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      for (const unauthorized of [otherUser, admin, pauser]) {
        await expect(asSigner(payment, unauthorized).grantAccess(imageId, buyer.address))
          .to.be.revertedWithCustomError(payment, "NotOwner")
          .withArgs(imageId, unauthorized.address);
      }

      await expect(asSigner(payment, owner).grantAccess(999n, buyer.address))
        .to.be.revertedWithCustomError(payment, "ImageNotFound")
        .withArgs(999n);

      await asSigner(registry, owner).suspendImage(imageId);
      await expect(asSigner(payment, owner).grantAccess(imageId, buyer.address))
        .to.be.revertedWithCustomError(payment, "ImageNotActive")
        .withArgs(imageId);
    });

    it("AP-06: revokes access including while Suspended, restores unrevoked access on activate, and keeps revoked access inactive", async function () {
      const { registry, payment, owner, owner2, buyer, otherUser, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      await asSigner(payment, owner).grantAccess(imageId, buyer.address);
      await asSigner(payment, owner).grantAccess(imageId, otherUser.address);
      await asSigner(payment, owner).grantAccess(imageId, owner2.address);

      await expect(asSigner(payment, owner).revokeAccess(imageId, buyer.address))
        .to.emit(payment, "AccessRevoked")
        .withArgs(imageId, buyer.address);
      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);

      // Suspend image and revoke otherUser while Suspended; leave owner2 unrevoked
      await asSigner(registry, owner).suspendImage(imageId);
      expect(await payment.hasAccess(imageId, otherUser.address)).to.equal(false);
      expect(await payment.hasAccess(imageId, owner2.address)).to.equal(false);

      await expect(asSigner(payment, owner).revokeAccess(imageId, otherUser.address))
        .to.emit(payment, "AccessRevoked")
        .withArgs(imageId, otherUser.address);

      // Reactivate image: revoked users stay denied, unrevoked user regains access
      await asSigner(registry, owner).activateImage(imageId);
      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);
      expect(await payment.hasAccess(imageId, otherUser.address)).to.equal(false);
      expect(await payment.hasAccess(imageId, owner2.address)).to.equal(true);
    });

    it("AP-07: rejects revokeAccess for non-granted users, zero address, non-owners, and missing images", async function () {
      const { ethers, payment, admin, owner, buyer, otherUser, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      await expect(
        asSigner(payment, owner).revokeAccess(imageId, ethers.ZeroAddress),
      ).to.be.revertedWithCustomError(payment, "InvalidParameters");

      await expect(asSigner(payment, owner).revokeAccess(imageId, buyer.address))
        .to.be.revertedWithCustomError(payment, "AccessNotGranted")
        .withArgs(imageId, buyer.address);

      await asSigner(payment, owner).grantAccess(imageId, buyer.address);

      for (const unauthorized of [otherUser, admin]) {
        await expect(asSigner(payment, unauthorized).revokeAccess(imageId, buyer.address))
          .to.be.revertedWithCustomError(payment, "NotOwner")
          .withArgs(imageId, unauthorized.address);
      }

      await expect(asSigner(payment, owner).revokeAccess(999n, buyer.address))
        .to.be.revertedWithCustomError(payment, "ImageNotFound")
        .withArgs(999n);

      await asSigner(payment, owner).revokeAccess(imageId, buyer.address);
      await expect(asSigner(payment, owner).revokeAccess(imageId, buyer.address))
        .to.be.revertedWithCustomError(payment, "AccessNotGranted")
        .withArgs(imageId, buyer.address);
    });

    it("AP-14: grants automatic access to the owner only when Active and returns false for Suspended, missing, or zero address", async function () {
      const { ethers, registry, payment, owner, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);

      expect(await payment.hasAccess(imageId, owner.address)).to.equal(true);
      expect(await payment.hasAccess(imageId, ethers.ZeroAddress)).to.equal(false);
      expect(await payment.hasAccess(999n, owner.address)).to.equal(false);

      await asSigner(registry, owner).suspendImage(imageId);
      expect(await payment.hasAccess(imageId, owner.address)).to.equal(false);

      await asSigner(registry, owner).activateImage(imageId);
      expect(await payment.hasAccess(imageId, owner.address)).to.equal(true);
    });
  });

  describe("Purchasing access and deadlines (AP-08..AP-13)", function () {
    it("AP-08: purchases access before deadline, credits owner internal balance, and emits AccessPurchased", async function () {
      const { ethers, payment, owner, buyer, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);

      const ownerEthBefore = await ethers.provider.getBalance(owner.address);
      const deadline = await futureDeadline(3600);

      await expect(
        asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price }),
      )
        .to.emit(payment, "AccessPurchased")
        .withArgs(imageId, buyer.address, owner.address, price);

      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);
      expect(await payment.balanceOf(owner.address)).to.equal(price);
      expect(await ethers.provider.getBalance(await payment.getAddress())).to.equal(price);
      // Pull-payment: owner's wallet ETH does not increase during buyAccess
      expect(await ethers.provider.getBalance(owner.address)).to.equal(ownerEthBefore);
    });

    it("AP-09: succeeds when block.timestamp equals deadline exactly (inclusive boundary)", async function () {
      const { payment, owner, buyer, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);

      const latest = await connection.networkHelpers.time.latest();
      const exactDeadline = latest + 120;
      await connection.networkHelpers.time.setNextBlockTimestamp(exactDeadline);

      await expect(
        asSigner(payment, buyer).buyAccess(imageId, BigInt(exactDeadline), { value: price }),
      )
        .to.emit(payment, "AccessPurchased")
        .withArgs(imageId, buyer.address, owner.address, price);

      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);
    });

    it("AP-10: reverts with DeadlineExpired after local network time advances past deadline", async function () {
      const { payment, owner, buyer, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);

      const deadline = await futureDeadline(60);
      await connection.networkHelpers.time.increase(61);

      await expect(
        asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price }),
      ).to.be.revertedWithCustomError(payment, "DeadlineExpired");

      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);
      expect(await payment.balanceOf(owner.address)).to.equal(0n);
    });

    it("AP-11: rejects disabled sale, underpayment, overpayment, and price change before execution", async function () {
      const { ethers, payment, owner, buyer, price, imageId } =
        await connection.networkHelpers.loadFixture(deployFixture);
      const deadline = await futureDeadline(3600);

      // Sale disabled
      await expect(
        asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price }),
      )
        .to.be.revertedWithCustomError(payment, "SaleDisabled")
        .withArgs(imageId);

      // Enable sale
      await asSigner(payment, owner).setSale(imageId, price, true);

      // Underpayment
      await expect(
        asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price - 1n }),
      )
        .to.be.revertedWithCustomError(payment, "WrongPayment")
        .withArgs(price, price - 1n);

      // Overpayment
      await expect(
        asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price + 1n }),
      )
        .to.be.revertedWithCustomError(payment, "WrongPayment")
        .withArgs(price, price + 1n);

      // Price changed by owner before buyer's transaction executes (front-running protection)
      const higherPrice = ethers.parseEther("0.2");
      await asSigner(payment, owner).setSale(imageId, higherPrice, true);
      await expect(
        asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price }),
      )
        .to.be.revertedWithCustomError(payment, "WrongPayment")
        .withArgs(higherPrice, price);

      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);
      expect(await payment.balanceOf(owner.address)).to.equal(0n);
    });

    it("AP-12: rejects repeated purchase and owner attempting to buy their own image", async function () {
      const { payment, owner, buyer, otherUser, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);
      const deadline = await futureDeadline(3600);

      await expect(
        asSigner(payment, owner).buyAccess(imageId, deadline, { value: price }),
      )
        .to.be.revertedWithCustomError(payment, "AlreadyHasAccess")
        .withArgs(imageId, owner.address);

      await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });
      await expect(
        asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price }),
      )
        .to.be.revertedWithCustomError(payment, "AlreadyHasAccess")
        .withArgs(imageId, buyer.address);

      await asSigner(payment, owner).grantAccess(imageId, otherUser.address);
      await expect(
        asSigner(payment, otherUser).buyAccess(imageId, deadline, { value: price }),
      )
        .to.be.revertedWithCustomError(payment, "AlreadyHasAccess")
        .withArgs(imageId, otherUser.address);

      expect(await payment.balanceOf(owner.address)).to.equal(price);
    });

    it("AP-13: rejects buyAccess for non-existent and Suspended images without changing state", async function () {
      const { registry, payment, owner, buyer, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);
      const deadline = await futureDeadline(3600);

      await expect(
        asSigner(payment, buyer).buyAccess(999n, deadline, { value: price }),
      )
        .to.be.revertedWithCustomError(payment, "ImageNotFound")
        .withArgs(999n);

      await asSigner(registry, owner).suspendImage(imageId);
      await expect(
        asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price }),
      )
        .to.be.revertedWithCustomError(payment, "ImageNotActive")
        .withArgs(imageId);

      expect(await payment.balanceOf(owner.address)).to.equal(0n);
      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);
    });
  });

  describe("Withdrawals and reentrancy protection (AP-15, AP-16, AP-17)", function () {
    it("AP-15: supports partial and full withdrawals, updates ETH balances with gas accounting, and isolates owners", async function () {
      const { ethers, registry, payment, owner, owner2, buyer, hash2, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);
      const deadline = await futureDeadline(3600);

      // Register a second image for owner2
      await asSigner(registry, owner2).registerImage(SAMPLE_CID_2, hash2);
      const imageId2 = 2n;
      const price2 = ethers.parseEther("0.3");
      await asSigner(payment, owner2).setSale(imageId2, price2, true);

      await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });
      await asSigner(payment, buyer).buyAccess(imageId2, deadline, { value: price2 });

      expect(await payment.balanceOf(owner.address)).to.equal(price);
      expect(await payment.balanceOf(owner2.address)).to.equal(price2);

      // Partial withdrawal by owner
      const partial = ethers.parseEther("0.04");
      const ownerBefore = await ethers.provider.getBalance(owner.address);
      const tx1 = await asSigner(payment, owner).withdraw(partial);
      const receipt1 = await tx1.wait();
      const gasCost1 = BigInt(receipt1!.gasUsed) * BigInt(receipt1!.gasPrice);

      await expect(tx1).to.emit(payment, "FundsWithdrawn").withArgs(owner.address, partial);
      expect(await ethers.provider.getBalance(owner.address)).to.equal(
        ownerBefore + partial - gasCost1,
      );
      expect(await payment.balanceOf(owner.address)).to.equal(price - partial);
      // owner2 balance is completely unaffected
      expect(await payment.balanceOf(owner2.address)).to.equal(price2);

      // Full remaining withdrawal by owner
      const remaining = price - partial;
      await expect(asSigner(payment, owner).withdraw(remaining))
        .to.emit(payment, "FundsWithdrawn")
        .withArgs(owner.address, remaining);
      expect(await payment.balanceOf(owner.address)).to.equal(0n);

      // Solvency invariant: contract balance >= sum of remaining owner balances
      const contractBalance = await ethers.provider.getBalance(await payment.getAddress());
      expect(contractBalance).to.be.greaterThanOrEqual(
        await payment.balanceOf(owner2.address),
      );
      expect(contractBalance).to.equal(price2);
    });

    it("AP-16: rejects zero withdrawal, over-withdrawal, and unauthorized withdrawal of other owners' funds", async function () {
      const { payment, admin, owner, buyer, otherUser, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);
      const deadline = await futureDeadline(3600);

      await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });

      await expect(asSigner(payment, owner).withdraw(0n)).to.be.revertedWithCustomError(
        payment,
        "InvalidParameters",
      );

      await expect(asSigner(payment, owner).withdraw(price + 1n))
        .to.be.revertedWithCustomError(payment, "InsufficientBalance")
        .withArgs(price, price + 1n);

      // Neither admin nor other users can withdraw owner's balance
      for (const caller of [admin, otherUser, buyer]) {
        await expect(asSigner(payment, caller).withdraw(price))
          .to.be.revertedWithCustomError(payment, "InsufficientBalance")
          .withArgs(0n, price);
      }

      expect(await payment.balanceOf(owner.address)).to.equal(price);
    });

    it("AP-17a: blocks reentrancy attack on withdraw with a real earned balance and preserves solvency", async function () {
      const { ethers, registry, payment, owner, buyer, hash2, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);
      const deadline = await futureDeadline(3600);

      // Honest owner earns balance so contract holds more ETH than attacker's own balance
      await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });

      // Deploy attacker contract and let it earn a real balance through normal business flow
      const attacker = await ethers.deployContract("ReentrantAttacker", [
        await registry.getAddress(),
        await payment.getAddress(),
      ]);
      const attackerPrice = ethers.parseEther("0.05");
      await attacker.registerAndEnableSale(SAMPLE_CID_2, hash2, attackerPrice);
      const attackerImageId = 2n;

      await asSigner(payment, buyer).buyAccess(attackerImageId, deadline, {
        value: attackerPrice,
      });

      const attackerAddr = await attacker.getAddress();
      expect(await payment.balanceOf(attackerAddr)).to.equal(attackerPrice);

      // Configure reentrant call for half of attackerPrice (within contract ETH, tests ReentrancyGuard)
      const firstWithdrawal = ethers.parseEther("0.02");
      await attacker.configureAttack(true, firstWithdrawal);

      await attacker.triggerWithdraw(firstWithdrawal);

      // Confirm reentrancy was actually attempted and blocked by ReentrancyGuardReentrantCall
      expect(await attacker.reentryAttempts()).to.equal(1n);
      expect(await attacker.reentryBlocked()).to.equal(true);
      const expectedSelector = ethers
        .id("ReentrancyGuardReentrantCall()")
        .slice(0, 10);
      expect(await attacker.lastErrorSelector()).to.equal(expectedSelector);

      // Attacker received only the single legitimate withdrawal; honest owner's balance is intact
      expect(await ethers.provider.getBalance(attackerAddr)).to.equal(firstWithdrawal);
      expect(await payment.balanceOf(attackerAddr)).to.equal(
        attackerPrice - firstWithdrawal,
      );
      expect(await payment.balanceOf(owner.address)).to.equal(price);

      const contractBalance = await ethers.provider.getBalance(await payment.getAddress());
      const sumBalances =
        (await payment.balanceOf(owner.address)) +
        (await payment.balanceOf(attackerAddr));
      expect(contractBalance).to.be.greaterThanOrEqual(sumBalances);
    });

    it("AP-17b: reverts with TransferFailed and rolls back internal balance when recipient rejects ETH", async function () {
      const { ethers, registry, payment, buyer, hash2 } =
        await connection.networkHelpers.loadFixture(deployFixture);
      const deadline = await futureDeadline(3600);

      const attacker = await ethers.deployContract("ReentrantAttacker", [
        await registry.getAddress(),
        await payment.getAddress(),
      ]);
      const attackerPrice = ethers.parseEther("0.05");
      await attacker.registerAndEnableSale(SAMPLE_CID_2, hash2, attackerPrice);
      await asSigner(payment, buyer).buyAccess(2n, deadline, { value: attackerPrice });

      await attacker.setRejectEth(true);
      await expect(
        attacker.triggerWithdraw(attackerPrice),
      ).to.be.revertedWithCustomError(payment, "TransferFailed");

      // Internal balance is completely restored on revert
      expect(await payment.balanceOf(await attacker.getAddress())).to.equal(attackerPrice);
    });
  });

  describe("Emergency pause, cross-contract behavior, and prototype limitations (AP-18, AP-19)", function () {
    it("AP-18a: enforces AccessPayment pause policy while keeping revokeAccess, reads, and role admin open", async function () {
      const { payment, admin, pauser, owner, buyer, otherUser, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);
      const deadline = await futureDeadline(3600);

      await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });
      await asSigner(payment, owner).grantAccess(imageId, otherUser.address);

      await expect(asSigner(payment, pauser).pause())
        .to.emit(payment, "Paused")
        .withArgs(pauser.address);

      // Protected mutating functions revert during pause
      await expect(
        asSigner(payment, owner).setSale(imageId, price, false),
      ).to.be.revertedWithCustomError(payment, "EnforcedPause");
      await expect(
        asSigner(payment, owner).grantAccess(imageId, admin.address),
      ).to.be.revertedWithCustomError(payment, "EnforcedPause");
      await expect(
        asSigner(payment, admin).buyAccess(imageId, deadline, { value: price }),
      ).to.be.revertedWithCustomError(payment, "EnforcedPause");
      await expect(
        asSigner(payment, owner).withdraw(price),
      ).to.be.revertedWithCustomError(payment, "EnforcedPause");

      // hasAccess fails closed for both owner and permitted users
      expect(await payment.hasAccess(imageId, owner.address)).to.equal(false);
      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);

      // revokeAccess, view reads, and role management remain available during pause
      await expect(asSigner(payment, owner).revokeAccess(imageId, otherUser.address))
        .to.emit(payment, "AccessRevoked")
        .withArgs(imageId, otherUser.address);
      expect(await payment.balanceOf(owner.address)).to.equal(price);
      expect((await payment.getSale(imageId)).enabled).to.equal(true);

      const pauserRole = await payment.PAUSER_ROLE();
      await expect(asSigner(payment, admin).grantRole(pauserRole, otherUser.address))
        .to.emit(payment, "RoleGranted")
        .withArgs(pauserRole, otherUser.address, admin.address);

      // Unpause restores unrevoked access while revoked user stays revoked
      await expect(asSigner(payment, otherUser).unpause())
        .to.emit(payment, "Unpaused")
        .withArgs(otherUser.address);

      expect(await payment.hasAccess(imageId, owner.address)).to.equal(true);
      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);
      expect(await payment.hasAccess(imageId, otherUser.address)).to.equal(false);
    });

    it("AP-18b: enforces ImageRegistry pause fail-closed, rejects unauthorized pause, and rejects direct ETH", async function () {
      const { ethers, registry, payment, admin, pauser, owner, buyer, otherUser, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);
      const deadline = await futureDeadline(3600);

      await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });

      // Pausing ImageRegistry causes hasAccess to fail closed and blocks new purchases
      await asSigner(registry, pauser).pause();
      expect(await payment.hasAccess(imageId, owner.address)).to.equal(false);
      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);

      await expect(
        asSigner(payment, otherUser).buyAccess(imageId, deadline, { value: price }),
      )
        .to.be.revertedWithCustomError(payment, "ImageNotActive")
        .withArgs(imageId);

      // Owner can still withdraw earned funds and revoke access while ImageRegistry is paused
      await expect(asSigner(payment, owner).withdraw(price))
        .to.emit(payment, "FundsWithdrawn")
        .withArgs(owner.address, price);

      // Unpausing ImageRegistry restores existing unrevoked access
      await asSigner(registry, pauser).unpause();
      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);

      // Unauthorized pause / unpause on AccessPayment
      const pauserRole = await payment.PAUSER_ROLE();
      for (const unauthorized of [admin, owner, buyer]) {
        await expect(asSigner(payment, unauthorized).pause())
          .to.be.revertedWithCustomError(payment, "AccessControlUnauthorizedAccount")
          .withArgs(unauthorized.address, pauserRole);
      }

      await asSigner(payment, pauser).pause();
      for (const unauthorized of [admin, owner, buyer]) {
        await expect(asSigner(payment, unauthorized).unpause())
          .to.be.revertedWithCustomError(payment, "AccessControlUnauthorizedAccount")
          .withArgs(unauthorized.address, pauserRole);
      }
      await asSigner(payment, pauser).unpause();

      // Direct ETH transfer without buyAccess reverts
      await expect(
        buyer.sendTransaction({
          to: await payment.getAddress(),
          value: ethers.parseEther("0.01"),
        }),
      ).to.revert(ethers);
    });

    it("AP-19: revoking paid access does not auto-refund owner balance and allows repurchase", async function () {
      const { payment, owner, buyer, price, imageId } =
        await connection.networkHelpers.loadFixture(deployWithSaleFixture);
      const deadline = await futureDeadline(3600);

      await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });
      await asSigner(payment, owner).revokeAccess(imageId, buyer.address);

      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);
      // Documented limitation: owner balance remains credited without automatic refund
      expect(await payment.balanceOf(owner.address)).to.equal(price);

      // Revoked buyer may repurchase access
      await expect(
        asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price }),
      )
        .to.emit(payment, "AccessPurchased")
        .withArgs(imageId, buyer.address, owner.address, price);
      expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);
      expect(await payment.balanceOf(owner.address)).to.equal(price * 2n);
    });
  });
});
